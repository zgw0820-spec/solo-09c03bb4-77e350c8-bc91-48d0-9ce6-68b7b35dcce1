#!/usr/bin/env bash
# Batch-preserve and fault-resume demo against a running API.
#
# Stages:
#   1. seed 10 equal-length images where every slot is retired-unique
#   2. create a job and preserve with N=3 (checkpoint every 3 slots)
#   3. fault run: lose the retired source mid-job, prove the run stops at the
#      first failed slot while keeping earlier committed progress
#   4. query shows exactly the last committed progress
#   5. restore the source, resume the same job; only pending slots are handled,
#      each charged once, then issue the permit
#
# Requires: curl, jq, python3.
set -euo pipefail

API="${API:-http://localhost:8000}"
WORK="${WORK:-/tmp/rescue-batch-demo}"
STAMP="$(date +%s)"
JOB_FAULT="batch-fault-$STAMP"
JOB_QUOTA="batch-quota-$STAMP"
SEED="$(dirname "$(readlink -f "$0")")/seed_batch_images.py"

echo "== environment =="
curl -fsS "$API/health" | jq .
mkdir -p "$WORK"
python3 -I "$SEED" "$WORK" >/dev/null
SLOT_SIZE=$(jq -r '.slot_size' "$WORK/expected.json")
COUNT=$(jq -r '.slots' "$WORK/expected.json")
QUOTA=$(( COUNT * SLOT_SIZE ))

echo "== 1. create jobs (slots: $COUNT, quota: $QUOTA bytes) =="
create_job() {
  curl -fsS -X POST "$API/jobs" -H 'Content-Type: application/json' \
    -d "$(jq -n --arg job "$1" --arg snap "$WORK/snapshot.bin" \
        --arg ret "$WORK/retired.bin" --arg kept "$WORK/kept.bin" \
        --argjson quota "$2" \
        '{job_id:$job, snapshot_path:$snap, retired_path:$ret, kept_path:$kept, quota_bytes:$quota}')"
}
create_job "$JOB_FAULT" "$QUOTA" | jq '{job_id, slots: (.slots | length)}'
create_job "$JOB_QUOTA" "$(( 2 * SLOT_SIZE ))" | jq '{job_id, slots: (.slots | length)}'

echo "== 2. quota shortfall: stop at first failed slot, keep verified prefix =="
curl -fsS -X POST "$API/jobs/$JOB_QUOTA/preserve?max_redo_slots=3" \
  | jq '{stored_now, stored_total, pending_slots, errors, manifest_writes}'

echo "== 3. fault run: commit slots 0,1,3, then the retired source disappears =="
for slot in 0 1 3; do
  curl -fsS -X POST "$API/jobs/$JOB_FAULT/slots/$slot/preserve" | jq -c '{index, stored_total}'
done
mv "$WORK/retired.bin" "$WORK/retired.bin.gone"
curl -fsS -X POST "$API/jobs/$JOB_FAULT/preserve?max_redo_slots=3" \
  | jq '{stored_now, stored_total, pending_slots, errors, manifest_writes}'

echo "== 4. query reflects only the last committed progress =="
curl -fsS "$API/jobs/$JOB_FAULT" \
  | jq '{stored_slots, pending_slots, quota_used, quota_remaining}'

echo "== 5. restart/resume: restore the source, redo only pending slots =="
mv "$WORK/retired.bin.gone" "$WORK/retired.bin"
RESUMED=$(curl -fsS -X POST "$API/jobs/$JOB_FAULT/preserve?max_redo_slots=3")
echo "$RESUMED" | jq '{stored_now, stored_total, pending_slots, quota_used, manifest_writes}'
test "$(echo "$RESUMED" | jq -r '.quota_used')" = "$QUOTA" \
  || { echo "quota charged more than once"; exit 1; }

echo "== 6. full read-back verify + permit, then fetch by permit =="
curl -fsS -X POST "$API/jobs/$JOB_FAULT/verify" | jq '{verified}'
curl -fsS -X POST "$API/jobs/$JOB_FAULT/permit" | jq '{permit_id, slots: (.slots | length)}'
for slot in $(jq -r '.rescue_slots[]' "$WORK/expected.json"); do
  curl -fsS "$API/jobs/$JOB_FAULT/slots/$slot" -o "$WORK/fetched-$slot.bin"
  expected=$(jq -r --arg s "$slot" '.expected_sha256[$s]' "$WORK/expected.json")
  actual=$(python3 -I -c \
    "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" \
    "$WORK/fetched-$slot.bin")
  test "$expected" = "$actual" || { echo "slot $slot MISMATCH"; exit 1; }
done
echo "all $(jq -r '.slots' "$WORK/expected.json") archived slots match by permit"

echo "== batch demo complete =="
