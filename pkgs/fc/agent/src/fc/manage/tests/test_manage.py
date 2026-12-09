from unittest.mock import MagicMock, Mock, patch

import fc.manage.manage
import responses
from fc.manage.manage import Channel
from pytest import fixture, raises
from requests import HTTPError


def expr_url(url):
    return url + "nixexprs.tar.xz"


def test_channel_eq(logger):
    ch1 = Channel(logger, "file://1")
    ch2 = Channel(logger, "file://2")
    assert ch1 == ch1
    assert ch1 != ch2


def test_channel_str_local_checkout(logger):
    channel = Channel(logger, "file://1", name="name", environment="env")
    assert str(channel) == "<Channel name=name, version=local-checkout, from=1>"


def test_channel_str(logger, mocked_responses):
    url = "https://hydra.flyingcircus.io/build/54522/download/1/nixexprs.tar.xz"
    mocked_responses.add(responses.HEAD, url)
    channel = Channel(logger, url, name="name", environment="env")
    assert str(channel) == f"<Channel name=name, version=unknown, from={url}>"


def test_channel_from_expr_url(logger, mocked_responses):
    url = "https://hydra.flyingcircus.io/build/54522/download/1/nixexprs.tar.xz"
    mocked_responses.add(responses.HEAD, url)
    ch = Channel(logger, url)
    assert ch.resolved_url == url


def test_channel_from_url_with_redirect(logger, mocked_responses):
    url = "https://hydra.flyingcircus.io/channel/custom/flyingcircus/fc-19.03-staging/release/"
    final_url = (
        "https://hydra.flyingcircus.io/build/54715/download/1/nixexprs.tar.xz"
    )

    mocked_responses.add(
        responses.HEAD,
        expr_url(url),
        status=302,
        headers={"Location": final_url},
    )
    mocked_responses.add(responses.HEAD, final_url)
    ch = Channel(logger, url)
    assert ch.resolved_url == final_url


def test_channel_wrong_url_should_raise(logger, mocked_responses):
    url = "https://nothing.here/"
    mocked_responses.add(responses.HEAD, expr_url(url), status=404)

    c = Channel(logger, url)
    with raises(HTTPError):
        c.resolved_url


@patch("fc.util.nixos.switch")
@patch("fc.util.nixos.current_nixos_channel_url")
def test_switch_without_internet_when_update_channel_false(
    mock_current_nixos_channel_url,
    mock_nixos_switch,
    logger,
    tmp_path,
):
    mock_current_nixos_channel_url.return_value = (
        "https://hydra.flyingcircus.io/build/54522/download/1/nixexprs.tar.xz"
    )

    enc = {
        "parameters": {
            "environment_url": (
                "https://hydra.flyingcircus.io/build/54522/download/1/nixexprs.tar.xz"
            ),
            "environment": "fc-21.05-production",
        }
    }
    mock_nixos_switch.return_value = True

    result = fc.manage.manage.switch(
        log=logger,
        enc=enc,
        specialisation="keep-current",
        lock_dir=tmp_path,
        update_channel=False,
    )

    assert result is True
    # When update_channel=False, switch() must pass channel=None to nixos.switch
    # so that the system switches using the cached channel without downloading updates.
    mock_nixos_switch.assert_called_once_with(
        channel=None,
        specialisation="keep-current",
        lock_dir=tmp_path,
        lazy=False,
        show_trace=False,
        intended_switch_type="switch",
        log=logger,
    )


def _enc(channel_url, environment="fc-26.11-production"):
    return {
        "parameters": {
            "environment_url": channel_url,
            "environment": environment,
        }
    }


@patch("fc.util.nixos.switch")
@patch("fc.util.nixos.update_system_channel")
@patch("fc.util.nixos.resolve_url_redirects")
@patch("fc.util.nixos.current_nixos_channel_url")
def test_switch_update_channel_sets_nixos_channel(
    mock_current_nixos_channel_url,
    mock_resolve_url_redirects,
    mock_update_system_channel,
    mock_nixos_switch,
    logger,
    tmp_path,
):
    channel_url = (
        "https://hydra.flyingcircus.io/channel/custom/flyingcircus/"
        "fc-26.11-production/release/"
    )
    resolved_url = channel_url + "nixexprs.tar.xz"
    mock_current_nixos_channel_url.return_value = (
        "https://hydra.flyingcircus.io/build/54522/download/1/nixexprs.tar.xz"
    )
    mock_resolve_url_redirects.return_value = resolved_url
    mock_nixos_switch.return_value = True

    result = fc.manage.manage.switch(
        log=logger,
        enc=_enc(channel_url),
        specialisation="keep-current",
        lock_dir=tmp_path,
        update_channel=True,
    )

    assert result is True
    # update_channel=True must also persist the channel for nix-channel, so
    # that the next plain `nixos-rebuild` (or fc-manage without -u) uses it.
    mock_update_system_channel.assert_called_once_with(resolved_url, logger)


@patch("fc.util.nixos.switch")
@patch("fc.util.nixos.update_system_channel")
@patch("fc.util.nixos.resolve_url_redirects")
@patch("fc.util.nixos.current_nixos_channel_url")
def test_switch_without_update_channel_does_not_set_nixos_channel(
    mock_current_nixos_channel_url,
    mock_resolve_url_redirects,
    mock_update_system_channel,
    mock_nixos_switch,
    logger,
    tmp_path,
):
    channel_url = (
        "https://hydra.flyingcircus.io/channel/custom/flyingcircus/"
        "fc-26.11-production/release/"
    )
    mock_current_nixos_channel_url.return_value = (
        "https://hydra.flyingcircus.io/build/54522/download/1/nixexprs.tar.xz"
    )
    mock_resolve_url_redirects.return_value = channel_url + "nixexprs.tar.xz"
    mock_nixos_switch.return_value = True

    result = fc.manage.manage.switch(
        log=logger,
        enc=_enc(channel_url),
        specialisation="keep-current",
        lock_dir=tmp_path,
        update_channel=False,
    )

    assert result is True
    mock_update_system_channel.assert_not_called()


@patch("fc.util.nixos.switch")
@patch("fc.util.nixos.update_system_channel")
@patch("fc.util.nixos.current_nixos_channel_url")
def test_switch_update_channel_skips_setting_nixos_for_local_checkout(
    mock_current_nixos_channel_url,
    mock_update_system_channel,
    mock_nixos_switch,
    logger,
    tmp_path,
):
    mock_current_nixos_channel_url.return_value = (
        "https://hydra.flyingcircus.io/build/54522/download/1/nixexprs.tar.xz"
    )
    mock_nixos_switch.return_value = True

    result = fc.manage.manage.switch(
        log=logger,
        enc=_enc("file:///home/dev/nixpkgs"),
        specialisation="keep-current",
        lock_dir=tmp_path,
        update_channel=True,
    )

    assert result is True
    # Channel.load_nixos() raises for local checkouts by design, so the
    # update must be skipped there.
    mock_update_system_channel.assert_not_called()
