-- ORG-PLAN-652 C6b: the hosted job imports approvals made on the review facade's
-- signed-in page, so a page approval reaches the publisher without the operator's
-- terminal (D36).
--
-- The job runs as linkedin_publish_runtime, which holds no INSERT on publications
-- or approvals and keeps none: this migration grants no table privilege on either.
-- Its one door is import_page_approval, a SECURITY DEFINER function that accepts
-- only a pending, text-only, review-page row whose ids are derived from its digests,
-- for one Meta binding whose platform, account and native id match, and that applies
-- the ledger's import rule under a lock of the intent:
--   * the same payload digest returns the existing row (created = false);
--   * a lower or equal approval sequence never replaces a row of its operation;
--   * a newer sequence replaces a still-pending row (cancelled 'superseded' in the
--     same transaction) and is refused once the old row reached the provider.
-- PostgreSQL cannot verify the facade's ES256 signature, so authenticity is the
-- caller's check (social_publish.page_approval, against a reviewed trust document);
-- this function bounds what any caller can create.
--
-- page_import_cursors holds the job's position in the facade's decision feed, per
-- (scope, instance, binding). It only moves forward. A forged cursor can only make
-- the job import less, never more.
SET LOCAL search_path TO linkedin_publish;

CREATE TABLE IF NOT EXISTS page_import_cursors (
    scope        text        NOT NULL CHECK (scope ~ '^[a-z][a-z0-9-]{0,47}$'),
    instance_id  text        NOT NULL CHECK (instance_id ~ '^[a-z0-9][a-z0-9_-]{0,63}$'),
    binding_id   text        NOT NULL REFERENCES account_bindings (binding_id),
    after_seq    bigint      NOT NULL DEFAULT 0 CHECK (after_seq >= 0),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, instance_id, binding_id)
);

CREATE OR REPLACE FUNCTION page_cursor_forward() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, linkedin_publish, pg_temp AS $$
BEGIN
    IF NEW.after_seq < OLD.after_seq OR NEW.scope <> OLD.scope OR NEW.instance_id <> OLD.instance_id
       OR NEW.binding_id <> OLD.binding_id THEN
        RAISE EXCEPTION 'page_import:cursor_backwards' USING ERRCODE = '22023';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS page_cursor_forward ON page_import_cursors;
CREATE TRIGGER page_cursor_forward BEFORE UPDATE ON page_import_cursors
    FOR EACH ROW EXECUTE FUNCTION page_cursor_forward();
REVOKE ALL ON FUNCTION page_cursor_forward() FROM PUBLIC;

GRANT SELECT, INSERT ON page_import_cursors TO linkedin_publish_runtime;
GRANT UPDATE (after_seq, updated_at) ON page_import_cursors TO linkedin_publish_runtime;
GRANT SELECT ON page_import_cursors TO linkedin_publish_writer, linkedin_publish_commissioner;

CREATE OR REPLACE FUNCTION page_import_sequence(origin jsonb) RETURNS integer
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog AS $$
    SELECT CASE WHEN origin->>'sequence' ~ '^[0-9]{1,9}$' THEN (origin->>'sequence')::integer END
$$;
REVOKE ALL ON FUNCTION page_import_sequence(jsonb) FROM PUBLIC;

CREATE OR REPLACE FUNCTION import_page_approval(p_publication jsonb, p_approval jsonb, p_actor text)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, linkedin_publish, pg_temp AS $$
DECLARE
    v_origin   jsonb := p_publication->'origin';
    v_draft    jsonb := p_publication->'draft';
    v_pub      text  := p_publication->>'publication_id';
    v_digest   text  := p_publication->>'payload_digest';
    v_intent   text  := p_publication->>'intent_id';
    v_env      text  := v_origin->>'envelope_sha256';
    v_seq      integer := page_import_sequence(p_publication->'origin');
    v_expires  timestamptz;
    v_sched    timestamptz;
    b          account_bindings;
    found_row  publications;
    live_row   publications;
    superseded text;
BEGIN
    IF nullif(trim(coalesce(p_actor, '')), '') IS NULL
       OR v_origin->>'kind' IS DISTINCT FROM 'facade-page'
       OR p_publication->>'state' IS DISTINCT FROM 'pending'
       OR coalesce(p_publication->>'remote_id', p_publication->>'container_id',
                   p_publication->>'adapter', p_publication->>'failure_code') IS NOT NULL
       OR v_draft->>'action' IS NULL OR v_draft->>'action' NOT IN ('schedule_post', 'publish_post')
       OR jsonb_typeof(v_draft->'media') IS DISTINCT FROM 'array'
       OR jsonb_array_length(v_draft->'media') <> 0
       OR coalesce(v_env, '') !~ '^[0-9a-f]{64}$'
       OR coalesce(v_digest, '') !~ '^[0-9a-f]{64}$'
       OR v_draft->>'envelope_sha256' IS DISTINCT FROM v_env
       OR v_pub IS DISTINCT FROM 'pub_' || left(v_digest, 24)
       OR p_approval->>'approval_id' IS DISTINCT FROM 'page_' || left(v_env, 32)
       OR p_approval->>'publication_id' IS DISTINCT FROM v_pub
       OR p_approval->>'payload_digest' IS DISTINCT FROM v_digest
       OR p_approval->>'binding_id' IS DISTINCT FROM p_publication->>'binding_id'
       OR v_seq IS NULL OR v_seq < 1
       OR coalesce(v_origin->>'facade_seq', '') !~ '^[1-9][0-9]{0,18}$'
       OR coalesce(v_origin->>'actor', '') !~ '^entra:'
       OR p_approval->>'approved_by' IS DISTINCT FROM
          (v_origin->>'actor') || ' via ' || (v_origin->>'issuer') || ' (' || (v_origin->>'key_id') || ')'
       OR v_intent IS NULL OR array_length(string_to_array(v_intent, '/'), 1) <> 4
       OR p_publication->>'campaign_id' IS DISTINCT FROM split_part(v_intent, '/', 1)
       OR p_publication->>'account_id' IS DISTINCT FROM split_part(v_intent, '/', 2)
       OR p_publication->>'post_id' IS DISTINCT FROM
          split_part(v_intent, '/', 3) || '.' || split_part(v_intent, '/', 4) || '.' || v_seq::text
       OR v_draft->>'action' IS DISTINCT FROM split_part(v_intent, '/', 4)
       OR p_publication->>'operation' IS DISTINCT FROM v_draft->>'action'
    THEN
        RAISE EXCEPTION 'page_import:not_a_page_import' USING ERRCODE = '22023';
    END IF;

    SELECT * INTO b FROM account_bindings WHERE binding_id = p_publication->>'binding_id';
    IF NOT FOUND
       OR b.platform NOT IN ('facebook_page', 'instagram_professional')
       OR b.platform IS DISTINCT FROM p_publication->>'platform'
       OR b.platform IS DISTINCT FROM v_draft->>'platform'
       OR b.account_id IS DISTINCT FROM p_publication->>'account_id'
       OR b.native_account_id IS DISTINCT FROM v_draft->'account'->>'native_account_id'
       OR b.subject_kind IS DISTINCT FROM p_publication->>'subject_kind'
       OR b.subject_id IS DISTINCT FROM p_publication->>'subject_id'
    THEN
        RAISE EXCEPTION 'page_import:binding_mismatch' USING ERRCODE = '42501';
    END IF;

    v_sched := (p_publication->>'scheduled_at')::timestamptz;
    v_expires := (p_publication->>'expires_at')::timestamptz;
    IF v_expires <= now() OR v_expires <= v_sched THEN
        RAISE EXCEPTION 'page_import:approval_expired' USING ERRCODE = '22023';
    END IF;

    -- One owner per intent: serialize page imports of the intent, lock its rows, then decide.
    -- (A row lock alone cannot hold back a concurrent first import: there is no row yet.)
    PERFORM pg_advisory_xact_lock(hashtextextended('linkedin_publish.page_import:' || v_intent, 0));
    PERFORM 1 FROM publications WHERE intent_id = v_intent FOR UPDATE;
    SELECT * INTO found_row FROM publications WHERE intent_id = v_intent AND payload_digest = v_digest;
    IF FOUND THEN
        RETURN jsonb_build_object('publication_id', found_row.publication_id, 'created', false);
    END IF;
    IF EXISTS (SELECT 1 FROM publications
                WHERE intent_id = v_intent AND page_import_sequence(origin) >= v_seq) THEN
        RAISE EXCEPTION 'page_import:superseded' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO live_row FROM publications
     WHERE intent_id = v_intent AND state NOT IN ('cancelled', 'expired', 'failed');
    IF FOUND THEN
        IF live_row.state <> 'pending' THEN
            RAISE EXCEPTION 'page_import:old_action_unresolved' USING ERRCODE = '22023';
        END IF;
        UPDATE publications SET state = 'cancelled', failure_code = 'superseded', updated_at = now()
         WHERE publication_id = live_row.publication_id AND state = 'pending';
        INSERT INTO publication_events (publication_id, at, actor, kind, detail)
        VALUES (live_row.publication_id, now(), p_actor, 'superseded', '{}'::jsonb);
        superseded := live_row.publication_id;
    END IF;

    INSERT INTO publications (
        publication_id, subject_kind, subject_id, campaign_id, post_id, account_id,
        binding_id, payload_digest, draft, state, scheduled_at, expires_at,
        platform, intent_id, origin)
    VALUES (v_pub, b.subject_kind, b.subject_id, p_publication->>'campaign_id',
            p_publication->>'post_id', b.account_id, b.binding_id, v_digest, v_draft, 'pending',
            v_sched, v_expires, b.platform, v_intent, v_origin);
    INSERT INTO approvals (approval_id, publication_id, payload_digest, binding_id, approved_by, approved_at)
    VALUES (p_approval->>'approval_id', v_pub, v_digest, b.binding_id, p_approval->>'approved_by',
            (p_approval->>'approved_at')::timestamptz);
    INSERT INTO publication_events (publication_id, at, actor, kind, detail)
    VALUES (v_pub, now(), p_actor, 'imported',
            jsonb_build_object('state', 'pending', 'intent_id', v_intent,
                               'origin', 'facade-page', 'facade_seq', (v_origin->>'facade_seq')::bigint));
    RETURN jsonb_build_object('publication_id', v_pub, 'created', true, 'superseded', superseded);
END $$;
REVOKE ALL ON FUNCTION import_page_approval(jsonb, jsonb, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION import_page_approval(jsonb, jsonb, text) TO linkedin_publish_runtime, linkedin_publish_writer;
