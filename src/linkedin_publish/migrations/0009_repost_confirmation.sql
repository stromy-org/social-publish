-- The destination is the provider account, even after a token or binding change.
-- The approval digest still authenticates the full original payload and slot.
SET LOCAL search_path TO linkedin_publish;

CREATE FUNCTION repost_key(platform text, destination text, draft jsonb)
RETURNS bytea LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
    SELECT sha256(convert_to(jsonb_build_array(platform, destination,
        CASE WHEN platform = 'linkedin' THEN
            jsonb_strip_nulls((draft - 'author_urn' #- '{media,asset,filename}'
                              #- '{media,thumbnail,filename}') ||
                              jsonb_build_object('visibility', coalesce(draft->>'visibility', 'PUBLIC')))
             ELSE (draft - ARRAY['account','schema_version','slot_utc','envelope_sha256','caption_sha256'])
                  #- '{parent,comment_version}' END)::text, 'UTF8'))
$$;

CREATE TABLE post_content_owners (
    content_key bytea PRIMARY KEY,
    publication_id text NOT NULL REFERENCES publications ON DELETE CASCADE
);
CREATE TABLE repost_holds (
    publication_id text PRIMARY KEY REFERENCES publications ON DELETE CASCADE,
    original_id text NOT NULL REFERENCES publications,
    previous_not_before timestamptz,
    confirmed_at timestamptz,
    confirmed_by text,
    CHECK (publication_id <> original_id)
);

-- Every approved operation, including one imported from another sender, goes
-- through the same unique key. An upsert waits for a concurrent approver and
-- returns the committed owner even when both transactions started together.
CREATE FUNCTION register_repost(p publications) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, linkedin_publish, pg_temp AS $$
DECLARE
    destination text;
    original text;
    previous publications;
BEGIN
    IF p.draft->>'action' = 'reply' THEN RETURN; END IF;
    SELECT coalesce(author_urn, native_account_id) INTO STRICT destination
      FROM account_bindings WHERE binding_id = p.binding_id;
    INSERT INTO post_content_owners AS o VALUES (repost_key(p.platform, destination, p.draft), p.publication_id)
      ON CONFLICT (content_key) DO UPDATE SET publication_id = o.publication_id
      RETURNING publication_id INTO original;
    IF original = p.publication_id THEN RETURN; END IF;
    IF p.state IN ('sending','published','removed','unknown','scheduled','handoff') THEN
        -- A previously dispatched operation can arrive in a handover after a
        -- local pending copy. Give the historical operation priority.
        SELECT * INTO STRICT previous FROM publications WHERE publication_id = original FOR UPDATE;
        IF previous.state NOT IN ('pending','claimed') THEN RETURN; END IF;
        UPDATE post_content_owners SET publication_id = p.publication_id
          WHERE content_key = repost_key(p.platform, destination, p.draft);
        original := p.publication_id;
        p := previous;
    END IF;
    IF p.state NOT IN ('pending','claimed') THEN RETURN; END IF;
    INSERT INTO repost_holds(publication_id, original_id, previous_not_before)
      VALUES (p.publication_id, original, p.not_before) ON CONFLICT DO NOTHING;
    IF FOUND THEN
        -- Old schedulers already honour this field. Expiry and ordinary approval
        -- still apply; the original delivery window is never extended.
        UPDATE publications SET not_before = expires_at, failure_code = 'repost_confirmation_required'
          WHERE publication_id = p.publication_id;
        INSERT INTO publication_events(publication_id, at, actor, kind, detail)
          VALUES (p.publication_id, now(), 'ledger', 'repost_held', jsonb_build_object('original_id', original));
    END IF;
END $$;
REVOKE ALL ON FUNCTION register_repost(publications) FROM PUBLIC;

CREATE FUNCTION register_approved_content() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, linkedin_publish, pg_temp AS $$
DECLARE p publications;
BEGIN
    SELECT * INTO STRICT p FROM publications WHERE publication_id = NEW.publication_id FOR UPDATE;
    IF NEW.revoked_at IS NULL AND NEW.payload_digest = p.payload_digest AND NEW.binding_id = p.binding_id THEN
        PERFORM register_repost(p);
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER approval_repost_guard AFTER INSERT ON approvals
    FOR EACH ROW EXECUTE FUNCTION register_approved_content();
REVOKE ALL ON FUNCTION register_approved_content() FROM PUBLIC;

-- A direct send also passes through this boundary. Confirmation can release a
-- separate pending publication only. It cannot re-arm the first operation.
CREATE FUNCTION prevent_unconfirmed_repost() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, linkedin_publish, pg_temp AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM repost_holds WHERE publication_id = NEW.publication_id AND confirmed_at IS NULL)
    THEN RETURN NULL; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER publication_repost_guard BEFORE UPDATE OF state ON publications
    FOR EACH ROW WHEN (NEW.state IN ('claimed','sending') AND OLD.state IS DISTINCT FROM NEW.state)
    EXECUTE FUNCTION prevent_unconfirmed_repost();
REVOKE ALL ON FUNCTION prevent_unconfirmed_repost() FROM PUBLIC;

-- Observe committed history first, including removed posts and imported remote
-- schedules. Only approved pending rows participate in the second pass.
DO $$
DECLARE p publications;
BEGIN
    FOR p IN SELECT * FROM publications pub
        WHERE state IN ('published','removed','unknown','sending','scheduled','handoff','claimed')
           OR (state = 'pending' AND EXISTS (SELECT 1 FROM approvals a
               WHERE a.publication_id = pub.publication_id AND a.revoked_at IS NULL
                 AND a.binding_id = pub.binding_id AND a.payload_digest = pub.payload_digest))
        ORDER BY (state IN ('pending','claimed')), created_at, publication_id
    LOOP PERFORM register_repost(p); END LOOP;
END $$;

CREATE FUNCTION confirm_repost(p_id text, p_binding text, p_digest text, p_original text, p_actor text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, linkedin_publish, pg_temp AS $$
DECLARE h repost_holds;
BEGIN
    IF nullif(trim(p_actor),'') IS NULL THEN RETURN false; END IF;
    PERFORM 1 FROM publications p WHERE p.publication_id = p_id AND p.binding_id = p_binding
      AND p.payload_digest = p_digest AND p.state = 'pending' AND p.expires_at > now()
      AND EXISTS (SELECT 1 FROM approvals a WHERE a.publication_id = p_id AND a.payload_digest = p_digest
                  AND a.binding_id = p_binding AND a.revoked_at IS NULL)
      FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE repost_holds SET confirmed_by = p_actor, confirmed_at = now()
      WHERE publication_id = p_id AND original_id = p_original AND confirmed_at IS NULL RETURNING * INTO h;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE publications SET not_before = h.previous_not_before, failure_code = NULL, updated_at = now()
      WHERE publication_id = p_id;
    INSERT INTO publication_events(publication_id, at, actor, kind, detail)
      VALUES (p_id, now(), p_actor, 'repost_confirmed', jsonb_build_object('original_id', p_original, 'digest', p_digest));
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION confirm_repost(text,text,text,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION confirm_repost(text,text,text,text,text) TO linkedin_publish_writer;
GRANT SELECT ON repost_holds TO linkedin_publish_writer;
