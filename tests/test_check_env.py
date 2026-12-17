"""在无站点依赖和缺文件时，仍可区分网页与直接导出的准备情况。"""
import json
from pathlib import Path
import subprocess
import sys

import check_env


def test_check_missing_files(tmp_path, monkeypatch):
    monkeypatch.setattr(check_env, "ROOT", tmp_path)
    result = check_env.check()
    assert not result["offline_html_ready"] and not result["export_environment_ready"]
    assert "viewer.html" in result["missing_files"] and str(tmp_path) not in str(result)
    assert not list(tmp_path.iterdir())


def test_check_without_packages():
    script = Path(check_env.__file__)
    command = [sys.executable, "-B", "-S", str(script)]
    version = subprocess.check_output(command + ["--version"], text=True).strip()
    run = subprocess.run(command, text=True, capture_output=True)
    report = json.loads(run.stdout)
    assert run.returncode == 1 and not run.stderr
    assert report["skill_version"] == version == check_env.VERSION
    assert report["offline_html_ready"] and not report["export_environment_ready"]
    assert report["missing_modules"] and report["hints"] and not report["missing_files"]
    assert str(script.parent) not in str(report)
