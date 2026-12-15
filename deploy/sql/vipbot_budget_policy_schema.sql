BEGIN;

CREATE TABLE IF NOT EXISTS vipbot_budget_policy (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    daily_limit_usd numeric(10,2) NOT NULL CHECK (daily_limit_usd > 0 AND daily_limit_usd <= 10000),
    revision bigint NOT NULL CHECK (revision > 0),
    updated_by text NOT NULL CHECK (updated_by <> ''),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS vipbot_budget_policy_audit (
    id bigserial PRIMARY KEY,
    old_limit_usd numeric(10,2),
    new_limit_usd numeric(10,2) NOT NULL,
    revision bigint NOT NULL,
    actor text NOT NULL,
    reason text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);

REVOKE ALL ON vipbot_budget_policy, vipbot_budget_policy_audit FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tyslackai') THEN
        GRANT SELECT, INSERT, UPDATE ON TABLE vipbot_budget_policy TO tyslackai;
        GRANT SELECT, INSERT ON TABLE vipbot_budget_policy_audit TO tyslackai;
        GRANT USAGE, SELECT ON SEQUENCE vipbot_budget_policy_audit_id_seq TO tyslackai;
    END IF;
END $$;

COMMIT;
