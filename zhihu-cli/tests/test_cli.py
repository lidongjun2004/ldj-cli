"""CLI: --json contract, exit codes, human output and auth commands."""

from __future__ import annotations

import io
import json
import os
import stat

import pytest

from zhihu_cli.config import ConfigStore
from zhihu_cli.errors import AuthExpiredError, AuthRequiredError, RiskControlError


def _payload(text: str) -> dict:
    return json.loads(text)


def test_json_flag_before_and_after_subcommand(install_client, run_cli):
    install_client()
    before = run_cli("--json", "hot", "--limit", "2")
    after = run_cli("hot", "--limit", "2", "--json")

    assert before[0] == 0
    assert after[0] == 0
    assert _payload(before[1]) == _payload(after[1])


def test_success_json_contract(install_client, run_cli):
    install_client()
    code, out, err = run_cli("hot", "--json", "--limit", "1")

    payload = _payload(out)
    assert code == 0
    assert err == ""
    assert set(payload) == {"ok", "command", "data"}
    assert payload["ok"] is True
    assert payload["command"] == "hot"
    assert payload["data"]["count"] == 1
    assert payload["data"]["items"][0]["title"] == "问题一"
    assert payload["data"]["fresh_text"] == "热榜已更新"


def test_hot_limit_is_applied(install_client, run_cli):
    holder = install_client()
    code, out, _ = run_cli("hot", "--limit", "1", "--json")

    assert code == 0
    assert _payload(out)["data"]["count"] == 1
    assert holder["client"].calls[0] == ("hot", {"limit": 1})


@pytest.mark.parametrize("limit", ["0", "101", "-1"])
def test_hot_rejects_out_of_range_limit(install_client, run_cli, limit):
    install_client()
    code, out, _ = run_cli("hot", f"--limit={limit}", "--json")

    payload = _payload(out)
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INVALID_ARGUMENT"


def test_feed_error_json_and_exit_code(install_client, run_cli):
    install_client(errors={"feed": AuthRequiredError("身份未经过验证")})
    code, out, err = run_cli("feed", "--json")

    payload = _payload(out)
    assert code == 3
    assert err == ""
    assert payload["ok"] is False
    assert payload["command"] == "feed"
    assert payload["error"]["code"] == "AUTH_REQUIRED"
    assert payload["error"]["message"] == "身份未经过验证"


def test_risk_control_exit_code(install_client, run_cli):
    install_client(errors={"search": RiskControlError("被风控拦截")})
    code, out, _ = run_cli("search", "python", "--json")

    assert code == 4
    assert _payload(out)["error"]["code"] == "RISK_CONTROL"


def test_auth_expired_exit_code(install_client, run_cli):
    install_client(errors={"feed": AuthExpiredError("登录失效")})
    code, out, _ = run_cli("feed", "--json")

    assert code == 3
    assert _payload(out)["error"]["code"] == "AUTH_EXPIRED"


def test_human_mode_error_goes_to_stderr(install_client, run_cli):
    install_client(errors={"feed": AuthRequiredError("身份未经过验证", hint="先登录")})
    code, out, err = run_cli("feed")

    assert code == 3
    assert out == ""
    assert "AUTH_REQUIRED" in err
    assert "先登录" in err


def test_usage_error_is_json_with_exit_2(install_client, run_cli):
    install_client()
    code, out, _ = run_cli("--json", "hot", "--limit", "abc")

    payload = _payload(out)
    assert code == 2
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INVALID_ARGUMENT"


def test_usage_error_without_json_goes_to_stderr(install_client, run_cli):
    install_client()
    code, out, err = run_cli("hot", "--limit", "abc")

    assert code == 2
    assert out == ""
    assert "error" in err


def test_unknown_command_exits_2(install_client, run_cli):
    install_client()
    code, out, _ = run_cli("--json", "nope")

    assert code == 2
    assert _payload(out)["error"]["code"] == "INVALID_ARGUMENT"


def test_invalid_id_is_rejected(install_client, run_cli):
    install_client()
    code, out, _ = run_cli("question", "https://www.zhihu.com/people/someone", "--json")

    assert code == 1
    assert _payload(out)["error"]["code"] == "INVALID_ARGUMENT"


def test_question_uses_extracted_id_and_sort(install_client, run_cli):
    holder = install_client()
    code, out, _ = run_cli(
        "question",
        "https://www.zhihu.com/question/1001",
        "--answers",
        "2",
        "--sort",
        "updated",
        "--json",
    )

    payload = _payload(out)
    assert code == 0
    assert payload["data"]["question"]["id"] == 1001
    assert payload["data"]["answers_count"] == 1
    assert payload["data"]["sort"] == "updated"

    calls = dict(holder["client"].calls)
    assert calls["question"] == {"question_id": 1001}
    assert calls["answers"]["sort_by"] == "updated"
    assert calls["answers"]["limit"] == 2


def test_question_without_answers_skips_answer_request(install_client, run_cli):
    holder = install_client()
    code, out, _ = run_cli("question", "1001", "--answers", "0", "--json")

    assert code == 0
    assert _payload(out)["data"]["answers"] == []
    assert [name for name, _ in holder["client"].calls] == ["question"]


def test_answer_returns_plain_text_body(install_client, run_cli):
    install_client()
    code, out, _ = run_cli("answer", "https://www.zhihu.com/question/1001/answer/4004", "--json")

    payload = _payload(out)
    assert code == 0
    assert payload["command"] == "answer"
    assert payload["data"]["id"] == 4004
    assert payload["data"]["content_text"] == "正文段落\n\n- 要点"


def test_article_returns_plain_text_body(install_client, run_cli):
    install_client()
    code, out, _ = run_cli("article", "https://zhuanlan.zhihu.com/p/6006", "--json")

    assert code == 0
    assert _payload(out)["data"]["content_text"] == "## 小节\n\n正文"


def test_search_passes_type_and_cleans_highlights(install_client, run_cli):
    holder = install_client()
    code, out, _ = run_cli("search", " 知乎 ", "--type", "answer", "--json")

    payload = _payload(out)
    assert code == 0
    assert payload["data"]["query"] == "知乎"
    assert payload["data"]["type"] == "answer"
    assert "<em" not in json.dumps(payload, ensure_ascii=False)
    assert dict(holder["client"].calls)["search"]["search_type"] == "answer"


def test_search_rejects_empty_query(install_client, run_cli):
    install_client()
    code, out, _ = run_cli("search", "   ", "--json")

    assert code == 1
    assert _payload(out)["error"]["code"] == "INVALID_ARGUMENT"


def test_collections_without_id_lists_my_collections(install_client, run_cli):
    holder = install_client()
    code, out, _ = run_cli("collections", "--json")

    payload = _payload(out)
    assert code == 0
    assert payload["data"]["collections"][0]["id"] == 7007
    assert [name for name, _ in holder["client"].calls] == ["my_collections"]


def test_collections_with_id_returns_items_and_meta(install_client, run_cli):
    holder = install_client()
    code, out, _ = run_cli(
        "collections", "--id", "https://www.zhihu.com/collection/7007", "--json"
    )

    payload = _payload(out)
    assert code == 0
    assert payload["data"]["collection_id"] == 7007
    assert payload["data"]["collection"]["title"] == "收藏夹标题"
    assert payload["data"]["collection_error"] is None
    assert payload["data"]["count"] == 2
    assert [name for name, _ in holder["client"].calls] == ["collection_items", "collection"]


def test_collections_tolerates_metadata_failure(install_client, run_cli):
    install_client(errors={"collection": RiskControlError("被风控拦截")})
    code, out, _ = run_cli("collections", "--id", "7007", "--json")

    payload = _payload(out)
    assert code == 0
    assert payload["data"]["collection"] is None
    assert payload["data"]["collection_error"]["code"] == "RISK_CONTROL"
    assert payload["data"]["count"] == 2


def test_human_output_is_a_table(install_client, run_cli):
    install_client()
    code, out, err = run_cli("hot", "--limit", "2")

    assert code == 0
    assert err == ""
    assert "问题一" in out
    assert "100 万热度" in out


def test_doctor_offline_is_ok(install_client, run_cli):
    install_client()
    code, out, _ = run_cli("doctor", "--offline", "--json")

    payload = _payload(out)
    assert code == 0
    assert payload["data"]["ok"] is True
    checks = {check["name"]: check for check in payload["data"]["checks"]}
    assert checks["network"]["skipped"] is True
    assert checks["write_safety"]["detail"]["allowed_methods"] == ["DELETE", "GET", "POST"]
    assert checks["write_safety"]["detail"]["dry_run_supported"] is True
    assert checks["write_safety"]["detail"]["yes_required"] is True


def test_doctor_reports_network_failure(install_client, run_cli):
    install_client(errors={"hot": RiskControlError("被风控拦截")})
    code, out, _ = run_cli("doctor", "--json")

    payload = _payload(out)
    assert code == 1
    assert payload["data"]["ok"] is False
    checks = {check["name"]: check for check in payload["data"]["checks"]}
    assert checks["network"]["ok"] is False
    assert checks["network"]["detail"]["code"] == "RISK_CONTROL"


def test_doctor_flags_open_permissions(install_client, run_cli, isolated_config):
    install_client()
    store = ConfigStore(isolated_config)
    store.save(z_c0="fake-z-c0")
    os.chmod(store.config_file, 0o644)

    code, out, _ = run_cli("doctor", "--offline", "--json")

    payload = _payload(out)
    assert code == 1
    assert payload["data"]["config"]["warnings"]


def test_auth_set_from_stdin_then_status_and_clear(run_cli, monkeypatch, isolated_config):
    monkeypatch.setattr(
        "sys.stdin", io.StringIO("z_c0=fake-z-c0; d_c0=fake-d-c0; x-xsrftoken=fake-xsrf\n")
    )
    code, out, _ = run_cli("auth", "set", "--json")

    payload = _payload(out)
    assert code == 0
    assert payload["command"] == "auth set"
    assert payload["data"]["saved"] is True
    assert payload["data"]["credentials"]["z_c0"] == {"present": True, "length": len("fake-z-c0")}
    assert "fake-z-c0" not in out

    config_file = isolated_config / "config.json"
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(isolated_config.stat().st_mode) == 0o700

    code, out, _ = run_cli("auth", "status", "--json")
    status = _payload(out)["data"]
    assert code == 0
    assert status["credentials"]["configured"] is True
    assert status["credentials"]["cookie_extra"]["present"] is True
    assert "fake-z-c0" not in out
    assert "fake-xsrf" not in out

    code, out, _ = run_cli("auth", "clear", "--json")
    assert code == 0
    assert _payload(out)["data"]["removed"] is True
    assert not config_file.exists()


def test_auth_set_with_flags(run_cli):
    code, out, _ = run_cli("auth", "set", "--z-c0", "fake-z-c0", "--d-c0", "fake-d-c0", "--json")

    assert code == 0
    assert _payload(out)["data"]["credentials"]["d_c0"]["present"] is True


def test_auth_set_requires_z_c0(run_cli, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("d_c0=fake-d-c0"))
    code, out, _ = run_cli("auth", "set", "--json")

    assert code == 1
    assert _payload(out)["error"]["code"] == "CONFIG_ERROR"


def test_auth_set_rejects_empty_stdin(run_cli, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("   "))
    code, out, _ = run_cli("auth", "set", "--json")

    assert code == 1
    assert _payload(out)["error"]["code"] == "CONFIG_ERROR"


def test_auth_clear_without_file(run_cli):
    code, out, _ = run_cli("auth", "clear", "--json")

    assert code == 0
    assert _payload(out)["data"]["removed"] is False


def test_auth_guide_lists_steps(run_cli):
    code, out, _ = run_cli("auth", "guide", "--json")

    payload = _payload(out)
    assert code == 0
    assert payload["command"] == "auth guide"
    assert len(payload["data"]["steps"]) >= 3
    assert "ZHIHU_CLI_Z_C0" in payload["data"]["env"]


def test_version_exits_zero(run_cli):
    code, out, _ = run_cli("--version")

    assert code == 0
    assert "zhihu-cli" in out
