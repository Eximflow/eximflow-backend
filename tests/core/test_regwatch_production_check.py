"""#169: staging and production refuse the scripted page fetcher (`WEB_FETCH_PROVIDER=fake`)."""

from __future__ import annotations

import pytest

from app.core.constants import AppEnv
from app.core.exceptions import ConfigError
from app.core.production_checks import ensure_production_config, production_problems
from tests.core.production_config import valid


@pytest.mark.parametrize("app_env", [AppEnv.STAGING, AppEnv.PRODUCTION])
def test_fake_web_fetcher_is_refused_outside_dev(app_env: AppEnv) -> None:
    problems = production_problems(valid(app_env, web_fetch_provider="fake"))
    assert [p.setting for p in problems] == ["WEB_FETCH_PROVIDER"]
    with pytest.raises(ConfigError, match="WEB_FETCH_PROVIDER"):
        ensure_production_config(valid(app_env, web_fetch_provider="fake"))
    assert production_problems(valid(app_env, web_fetch_provider="http")) == []


@pytest.mark.parametrize("app_env", [AppEnv.DEVELOPMENT, AppEnv.TEST])
def test_fake_web_fetcher_is_fine_in_dev_and_test(app_env: AppEnv) -> None:
    assert production_problems(valid(app_env, web_fetch_provider="fake")) == []
