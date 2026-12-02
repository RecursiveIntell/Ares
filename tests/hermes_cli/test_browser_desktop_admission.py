import argparse

import pytest

from hermes_cli.browser_desktop import browser_desktop_paths
from hermes_cli.subcommands.dashboard import build_dashboard_parser


@pytest.fixture
def launch(tmp_path):
    dist = tmp_path / "checkout" / "apps" / "desktop" / "dist-webapp"
    dist.mkdir(parents=True)
    (dist / "index.html").touch()
    home = tmp_path / "home"
    agent_home = home / ".ares"
    agent_home.mkdir(parents=True)
    share = home / "share"
    share.mkdir()
    return dict(
        project=tmp_path / "checkout", host="127.0.0.1", public_url="",
        files_root=str(share), home=home, agent_home=agent_home,
    )


def test_only_dashboard_accepts_explicit_opt_in():
    parser = argparse.ArgumentParser()
    build_dashboard_parser(
        parser.add_subparsers(), cmd_dashboard=lambda args: None, cmd_dashboard_register=lambda args: None
    )
    assert parser.parse_args(["dashboard", "--browser-desktop"]).browser_desktop
    assert not parser.parse_args(["dashboard"]).browser_desktop
    with pytest.raises(SystemExit):
        parser.parse_args(["serve", "--browser-desktop"])


@pytest.mark.parametrize("public_url", ["", "https://ares.example.test"])
def test_selects_built_bundle_and_scoped_root(launch, public_url):
    dist, root = browser_desktop_paths(**(launch | {"public_url": public_url}))
    assert dist == launch["project"] / "apps" / "desktop" / "dist-webapp"
    assert root == launch["home"] / "share"


@pytest.mark.parametrize(("key", "value", "error"), [
    ("host", "0.0.0.0", "must bind"),
    ("host", "192.0.2.10", "must bind"),
    ("public_url", "http://ares.example.test", "HTTPS origin"),
    ("public_url", "https://ares.example.test/ares", "HTTPS origin"),
    ("files_root", "", "existing, absolute"),
    ("files_root", "share", "existing, absolute"),
])
def test_refuses_unsafe_launch_inputs(launch, key, value, error):
    with pytest.raises(ValueError, match=error):
        browser_desktop_paths(**(launch | {key: value}))


def test_refuses_home_and_agent_state(launch):
    credentials = launch["agent_home"] / "state"
    credentials.mkdir()
    for path in (launch["home"].parent, launch["home"], launch["agent_home"], credentials):
        with pytest.raises(ValueError, match="file root must"):
            browser_desktop_paths(**(launch | {"files_root": str(path)}))


@pytest.mark.linux_only
def test_refuses_alias_to_agent_home(launch):
    alias = launch["home"] / "alias"
    alias.symlink_to(launch["agent_home"], target_is_directory=True)
    with pytest.raises(ValueError, match="file root must"):
        browser_desktop_paths(**(launch | {"files_root": str(alias)}))


def test_refuses_missing_bundle_instead_of_serving_a_different_ui(launch):
    dist, _ = browser_desktop_paths(**launch)
    (dist / "index.html").unlink()
    with pytest.raises(ValueError, match="bundle is missing"):
        browser_desktop_paths(**launch)