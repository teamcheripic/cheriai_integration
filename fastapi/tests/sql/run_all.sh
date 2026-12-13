#!/bin/zsh
# Applies migrations 056–060 and 062 twice to a THROWAWAY local Postgres (stub
# Supabase schema) and runs the behaviour checks in tests.sql.
# Never point this at a real database.
# Usage: start a local postgres on 127.0.0.1:54329 (user postgres), then
#   zsh cheriai_integration/fastapi/tests/sql/run_all.sh
set -u
HERE=${0:A:h}; MIG=${HERE:h:h}/migrations
export PGHOST=127.0.0.1 PGPORT=${PGPORT:-54329} PGUSER=postgres
dropdb --if-exists cp_test && createdb cp_test || exit 1
psql -d cp_test -q -v ON_ERROR_STOP=1 -f $HERE/stub.sql -f $HERE/seed.sql || exit 1
for run in 1 2; do for f in 056_age_policy_consent 057_moderation 058_country_billing 059_admin_mfa 060_match_requests_contact_guard 062_match_quota_from_tier_config; do
  psql -d cp_test -q -v ON_ERROR_STOP=1 -f $MIG/$f.sql >/dev/null 2>&1 || { echo "apply run $run $f FAILED"; exit 1; }
  echo "apply run $run $f ok"
done; done
psql -d cp_test -f $HERE/tests.sql 2>&1 | grep -E '^(PASS|FAIL|===)'
psql -d cp_test -f $HERE/tests_060.sql 2>&1 | grep -E '^(PASS|FAIL|===)'
psql -d cp_test -f $HERE/tests_journey.sql 2>&1 | grep -E '^(PASS|FAIL|===)'
psql -d cp_test -f $HERE/tests_062.sql 2>&1 | grep -E '^(PASS|FAIL|===)'
# Server matching (063) needs 052 + 055, whose triggers change what the suites
# above may insert directly — so they're applied after those suites ran.
for run in 1 2; do for f in 052_public_profiles_safe 055_connect_visibility 063_server_matching; do
  psql -d cp_test -q -v ON_ERROR_STOP=1 -f $MIG/$f.sql >/dev/null 2>&1 || { echo "apply run $run $f FAILED"; exit 1; }
  echo "apply run $run $f ok"
done; done
psql -d cp_test -f $HERE/tests_063.sql 2>&1 | grep -E '^(PASS|FAIL|===)'
for run in 1 2; do
  psql -d cp_test -q -v ON_ERROR_STOP=1 -f $MIG/064_matching_server_only.sql >/dev/null 2>&1 || { echo "apply run $run 064 FAILED"; exit 1; }
  echo "apply run $run 064_matching_server_only ok"
done
psql -d cp_test -f $HERE/tests_064.sql 2>&1 | grep -E '^(PASS|FAIL|===)'
for run in 1 2; do
  psql -d cp_test -q -v ON_ERROR_STOP=1 -f $MIG/065_admin_control.sql >/dev/null 2>&1 || { echo "apply run $run 065 FAILED"; exit 1; }
  echo "apply run $run 065_admin_control ok"
done
psql -d cp_test -f $HERE/tests_065.sql 2>&1 | grep -E '^(PASS|FAIL|===)'
for run in 1 2; do
  psql -d cp_test -q -v ON_ERROR_STOP=1 -f $MIG/067_admin_wipes.sql >/dev/null 2>&1 || { echo "apply run $run 067 FAILED"; exit 1; }
  echo "apply run $run 067_admin_wipes ok"
done
psql -d cp_test -f $HERE/tests_067.sql 2>&1 | grep -E '^(PASS|FAIL|===)'
for run in 1 2; do
  psql -d cp_test -q -v ON_ERROR_STOP=1 -f $MIG/069_free_lifetime_intro_ledger.sql >/dev/null 2>&1 || { echo "apply run $run 069 FAILED"; exit 1; }
  echo "apply run $run 069_free_lifetime_intro_ledger ok"
done
psql -d cp_test -f $HERE/tests_069.sql 2>&1 | grep -E '^(PASS|FAIL|===)|ERROR'
for run in 1 2; do
  psql -d cp_test -q -v ON_ERROR_STOP=1 -f $MIG/070_official_only_isolation.sql >/dev/null 2>&1 || { echo "apply run $run 070 FAILED"; exit 1; }
  echo "apply run $run 070_official_only_isolation ok"
done
psql -d cp_test -f $HERE/tests_070.sql 2>&1 | grep -E '^(PASS|FAIL|===)|ERROR'
for run in 1 2; do
  psql -d cp_test -q -v ON_ERROR_STOP=1 -f $MIG/071_wipe_resets_introductions.sql >/dev/null 2>&1 || { echo "apply run $run 071 FAILED"; exit 1; }
  echo "apply run $run 071_wipe_resets_introductions ok"
done
psql -d cp_test -f $HERE/tests_071.sql 2>&1 | grep -E '^(PASS|FAIL|===)|ERROR'
