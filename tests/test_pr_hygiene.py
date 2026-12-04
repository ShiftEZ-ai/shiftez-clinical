from datetime import UTC, datetime

from scripts.pr_hygiene import unhandled_red_since


def test_reports_current_head_red_for_over_an_hour_until_a_later_push():
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    pushes = []
    pr = {"createdAt": "2026-01-01T09:00:00Z", "timelineItems": {"nodes": pushes}}
    failure = {"conclusion": "FAILURE", "completedAt": "2026-01-01T10:59:59Z"}
    assert unhandled_red_since(pr, [failure], now) == datetime.fromisoformat(failure["completedAt"])

    later_failure = {"state": "ERROR", "createdAt": "2026-01-01T11:00:00Z"}
    assert unhandled_red_since(pr, [failure, later_failure], now) is None

    pushes.append({"createdAt": "2026-01-01T11:00:01Z"})
    assert unhandled_red_since(pr, [failure], now) is None
