-- A copy that never reached the platform is not an original (ORG-PLAN-652 C6b).
--
-- 0009 made the first approved copy of a content key its owner for ever, so a
-- later approval of the same text was held as a "repost" even when the owner
-- had expired pending, failed definitely or been cancelled without ever
-- creating a remote object (live, 2026-11-30: an expired pending approval with
-- no remote id held its re-approval). The guard exists to stop a silent
-- duplicate of a post that IS or MAY BE live; a never-sent copy is neither.
--
-- A publication never reached the platform when it holds no provider locator
-- (`remote_id`, `post_urn`) and either is terminal without one (`failed` is a
-- definite refusal, `expired`, `cancelled`) or is still `pending` past its
-- window (it can no longer be sent: dispatch and confirm_repost both refuse an
-- expired window). Everything else still counts: `sending`, `unknown`,
-- `scheduled`, `handoff`, `published`, `removed`, an approved `pending` or
-- `claimed` copy inside its window, and any row that holds a locator (a
-- withdrawn Facebook schedule keeps its id and stays an original, on purpose).
--
-- Idempotent: every object is CREATE OR REPLACE / DROP IF EXISTS, and the
-- backfill only moves rows that are still wrong.
SET LOCAL search_path TO linkedin_publish;

CREATE OR REPLACE FUNCTION never_reached_platform(q publications)
RETURNS boolean LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
    SELECT q.remote_id IS NULL AND q.post_urn IS NULL
       AND (q.state IN ('failed','expired','cancelled') OR (q.state = 'pending' AND q.expires_at <= now()))
$$;
REVOKE ALL ON FUNCTION never_reached_platform(publications) FROM PUBLIC;

-- Hand a never-sent owner's content key to the best remaining original: one
-- that is or may be live first, else the oldest approved copy inside its
-- window. That copy's own hold is released; every other open hold is pointed
-- at it and stays held, so a third copy is still not a silent duplicate.
CREATE OR REPLACE FUNCTION release_never_sent_original(o publications) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, linkedin_publish, pg_temp AS $$
DECLARE
    destination text;
    key bytea;
    successor text;
    h repost_holds;
BEGIN
    IF NOT never_reached_platform(o) OR o.draft->>'action' = 'reply' THEN RETURN NULL; END IF;
    SELECT coalesce(author_urn, native_account_id) INTO destination
      FROM account_bindings WHERE binding_id = o.binding_id;
    IF destination IS NULL THEN RETURN NULL; END IF;
    key := repost_key(o.platform, destination, o.draft);
    SELECT q.publication_id INTO successor
      FROM publications q JOIN account_bindings b ON b.binding_id = q.binding_id
     WHERE q.publication_id <> o.publication_id
       AND q.platform = o.platform
       AND coalesce(b.author_urn, b.native_account_id) = destination
       AND (q.draft->>'action') IS DISTINCT FROM 'reply'
       AND NOT never_reached_platform(q)
       AND (q.state NOT IN ('pending','claimed')
            OR EXISTS (SELECT 1 FROM approvals a WHERE a.publication_id = q.publication_id
                         AND a.revoked_at IS NULL AND a.binding_id = q.binding_id
                         AND a.payload_digest = q.payload_digest))
       AND repost_key(q.platform, destination, q.draft) = key
     ORDER BY (q.state IN ('pending','claimed')), q.created_at, q.publication_id
     LIMIT 1;
    IF successor IS NULL THEN RETURN NULL; END IF;
    UPDATE post_content_owners SET publication_id = successor
     WHERE content_key = key AND publication_id = o.publication_id;
    FOR h IN SELECT * FROM repost_holds
              WHERE original_id = o.publication_id AND confirmed_at IS NULL
              ORDER BY publication_id FOR UPDATE
    LOOP
        IF h.publication_id = successor THEN
            UPDATE repost_holds SET confirmed_at = now(), confirmed_by = 'ledger:original_never_sent'
             WHERE publication_id = h.publication_id;
            UPDATE publications
               SET not_before = h.previous_not_before,
                   failure_code = CASE WHEN failure_code = 'repost_confirmation_required' THEN NULL
                                       ELSE failure_code END,
                   updated_at = now()
             WHERE publication_id = h.publication_id;
            INSERT INTO publication_events(publication_id, at, actor, kind, detail)
              VALUES (h.publication_id, now(), 'ledger', 'repost_released',
                      jsonb_build_object('original_id', o.publication_id, 'reason', 'original_never_sent'));
        ELSE
            UPDATE repost_holds SET original_id = successor WHERE publication_id = h.publication_id;
            INSERT INTO publication_events(publication_id, at, actor, kind, detail)
              VALUES (h.publication_id, now(), 'ledger', 'repost_held',
                      jsonb_build_object('original_id', successor, 'previous_original_id', o.publication_id));
        END IF;
    END LOOP;
    RETURN successor;
END $$;
REVOKE ALL ON FUNCTION release_never_sent_original(publications) FROM PUBLIC;

-- 0009's registration, except that a never-sent copy neither claims a key nor
-- holds anyone, and a never-sent owner yields the key before the comparison.
CREATE OR REPLACE FUNCTION register_repost(p publications) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, linkedin_publish, pg_temp AS $$
DECLARE
    destination text;
    key bytea;
    original text;
    previous publications;
BEGIN
    IF p.draft->>'action' = 'reply' THEN RETURN; END IF;
    IF never_reached_platform(p) THEN RETURN; END IF;
    SELECT coalesce(author_urn, native_account_id) INTO STRICT destination
      FROM account_bindings WHERE binding_id = p.binding_id;
    key := repost_key(p.platform, destination, p.draft);
    INSERT INTO post_content_owners AS o VALUES (key, p.publication_id)
      ON CONFLICT (content_key) DO UPDATE SET publication_id = o.publication_id
      RETURNING publication_id INTO original;
    IF original = p.publication_id THEN RETURN; END IF;
    SELECT * INTO STRICT previous FROM publications WHERE publication_id = original FOR UPDATE;
    IF never_reached_platform(previous) THEN
        PERFORM release_never_sent_original(previous);
        SELECT publication_id INTO STRICT original FROM post_content_owners WHERE content_key = key;
        IF original = previous.publication_id THEN
            UPDATE post_content_owners SET publication_id = p.publication_id WHERE content_key = key;
            RETURN;
        END IF;
        IF original = p.publication_id THEN RETURN; END IF;
        SELECT * INTO STRICT previous FROM publications WHERE publication_id = original FOR UPDATE;
    END IF;
    IF p.state IN ('sending','published','removed','unknown','scheduled','handoff') THEN
        -- A previously dispatched operation can arrive in a handover after a
        -- local pending copy. Give the historical operation priority.
        IF previous.state NOT IN ('pending','claimed') THEN RETURN; END IF;
        UPDATE post_content_owners SET publication_id = p.publication_id WHERE content_key = key;
        original := p.publication_id;
        p := previous;
    END IF;
    IF p.state NOT IN ('pending','claimed') THEN RETURN; END IF;
    INSERT INTO repost_holds(publication_id, original_id, previous_not_before)
      VALUES (p.publication_id, original, p.not_before) ON CONFLICT DO NOTHING;
    IF FOUND THEN
        UPDATE publications SET not_before = expires_at, failure_code = 'repost_confirmation_required'
          WHERE publication_id = p.publication_id;
        INSERT INTO publication_events(publication_id, at, actor, kind, detail)
          VALUES (p.publication_id, now(), 'ledger', 'repost_held', jsonb_build_object('original_id', original));
    END IF;
END $$;
REVOKE ALL ON FUNCTION register_repost(publications) FROM PUBLIC;

-- When an original closes without ever reaching the platform, its held copy is
-- released at that moment (the tick expires lapsed pending rows first, so the
-- same tick can then send the released copy inside its own window).
CREATE OR REPLACE FUNCTION release_repost_on_never_sent() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, linkedin_publish, pg_temp AS $$
BEGIN
    IF never_reached_platform(NEW) THEN PERFORM release_never_sent_original(NEW); END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION release_repost_on_never_sent() FROM PUBLIC;
DROP TRIGGER IF EXISTS publication_repost_release ON publications;
CREATE TRIGGER publication_repost_release AFTER UPDATE OF state ON publications
    FOR EACH ROW WHEN (NEW.state IN ('failed','expired','cancelled') AND OLD.state IS DISTINCT FROM NEW.state)
    EXECUTE FUNCTION release_repost_on_never_sent();

-- Backfill: every never-sent row that still owns a key or holds a copy yields
-- now, oldest first. A re-run finds nothing left to move.
DO $$
DECLARE o publications;
BEGIN
    FOR o IN SELECT * FROM publications pub
        WHERE never_reached_platform(pub)
          AND (EXISTS (SELECT 1 FROM post_content_owners c WHERE c.publication_id = pub.publication_id)
               OR EXISTS (SELECT 1 FROM repost_holds h
                           WHERE h.original_id = pub.publication_id AND h.confirmed_at IS NULL))
        ORDER BY created_at, publication_id
    LOOP PERFORM release_never_sent_original(o); END LOOP;
END $$;
