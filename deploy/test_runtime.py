"""以合成環境驗證 Compose，不載入開發機的 .env。"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(not shutil.which("docker"), reason="需要 Docker Compose")
@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.test.yml"])
@pytest.mark.parametrize("configured", [True, False])
def test_model_environment(filename, configured):
    settings = {
        "NEWSLETTER_LLM_MODEL": "test-model",
        "NEWSLETTER_LLM_BASE_URL": "http://model.invalid/v1",
        "NEWSLETTER_LLM_API_KEY": "test-only",
    }
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "GMAIL_USER": "test",
           "GMAIL_APP_PASSWORD": "test", "NEWSLETTER_DATABASE_URL": "postgresql://db/test"}
    if configured:
        env.update(settings)
    output = subprocess.check_output(
        ["docker", "compose", "--env-file", os.devnull, "-f", filename, "config", "--format", "json"],
        cwd=ROOT, env=env,
    )
    services = json.loads(output)["services"]
    assert not settings.keys() & services["web"]["environment"].keys()
    for name, value in settings.items():
        assert services["worker"]["environment"][name] == (value if configured else "")
