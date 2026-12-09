"""Wire each guide's actions through the same transactional operator interface."""
from . import audiences, decisions, desk, index, intake, releases


def configure(db):
    releases.configure(db)
    audiences.configure(db)
    index.configure(db)
    desk.configure(db)
    intake.configure(db)


def stage(db, data):
    return releases.stage(db, data, decisions.validate, index.write)


ACTIONS = {
    "open-evidence-shelf": releases.create,
    "advance-evidence-clock": releases.advance,
    "edition-change-summary": releases.edition_changes,
    "stage-radio-segment-edition": stage,
    "publish-radio-segment-edition": releases.publish,
    "register-audience": audiences.grant,
    "revoke-audience": audiences.revoke,
    "show-audience": audiences.inspect,
    "check-audience-export": audiences.check_export,
    "review-audience-transfer": audiences.review_transfer,
    "reader-epoch-history": audiences.replay_summary,
    "compare-audience-epoch": audiences.profile_change,
    "find-aligned-radio-excerpts": index.answer,
    "verify-reference": index.verify,
    "recheck-proof-set": index.compare_proof_set,
    "diagnose-radio-anchor-timing": index.reconcile,
    "compare-evidence-questions": index.compare,
    "explain-retrieved-excerpts": index.explain,
    "open-radio-alignment-question": desk.open_file,
    "refine-evidence-question": desk.follow,
    "read-current-evidence": desk.reread,
    "list-evidence-turns": desk.recent_turns,
    "record-evidence-diagnostic": desk.record_diagnostic,
    "diagnostic-run-history": desk.diagnostic_timeline,
    "prepare-evidence-copy": desk.prepare,
    "issue-evidence-copy": desk.issue,
    "withdraw-evidence-copy": desk.withdraw,
    "register-tape-intake": intake.register_tapes,
    "publish-intake-gazette": intake.publish_gazette,
    "read-tape-intake-totals": intake.read_intake_totals,
    "read-intake-gazette": intake.read_gazette,
    "compare-intake-batch-issues": intake.compare_batch_issues,
}

# 写操作可凭 Idempotency-Key 安全重试；馆内回读与公报读取始终重读最新状态。
REPLAY_ACTIONS = {
    "register-tape-intake",
    "publish-intake-gazette",
}
