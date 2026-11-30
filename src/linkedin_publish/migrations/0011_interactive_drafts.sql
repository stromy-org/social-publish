-- The interactive runtime can stage immutable entries for review. Only the
-- approval writer can promote them into publications and record approval.
CREATE TABLE linkedin_publish.interactive_drafts (
    publication_id text PRIMARY KEY,
    binding_id text NOT NULL REFERENCES linkedin_publish.account_bindings(binding_id),
    campaign_id text NOT NULL,
    post_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    entry jsonb NOT NULL CHECK (jsonb_typeof(entry) = 'object'),
    UNIQUE (binding_id, campaign_id, post_id)
);
GRANT SELECT, INSERT ON linkedin_publish.interactive_drafts TO linkedin_publish_runtime;
GRANT SELECT ON linkedin_publish.interactive_drafts TO linkedin_publish_writer;
