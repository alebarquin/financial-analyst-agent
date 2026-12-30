import importlib

import pytest

import financial_analyst
from financial_analyst import config


def test_package_imports():
    assert financial_analyst.__version__ == "0.1.0"
    for name in ("financial_analyst.ingest", "financial_analyst.agent"):
        assert importlib.import_module(name) is not None


def test_sec_fair_access_settings():
    assert config.sec_user_agent() == "financial-analyst-agent example@example.com"
    assert 0 < config.SEC_MAX_REQUESTS_PER_SECOND <= 10
    assert config.SEC_SUBMISSIONS_URL.format(cik=320193).endswith("CIK0000320193.json")
    assert config.SEC_COMPANY_FACTS_URL.format(cik="320193").endswith("CIK0000320193.json")


@pytest.mark.parametrize("env", [{}, {"SEC_CONTACT_EMAIL": ""}, {"SEC_CONTACT_EMAIL": "nobody"}])
def test_sec_contact_is_required(env):
    with pytest.raises(config.MissingSecContactError, match="SEC_CONTACT_EMAIL"):
        config.sec_user_agent(env)
