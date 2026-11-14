"""Focused resource-boundary tests for the Pollinations plugin."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import types
from unittest.mock import Mock

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_plugin_module():
    """Load plugin.py with lightweight Limnoria stubs for isolated tests."""
    supybot = types.ModuleType("supybot")
    commands = types.ModuleType("supybot.commands")
    i18n = types.ModuleType("supybot.i18n")

    class Plugin:
        def __init__(self, irc=None):
            self.log = Mock()

    callbacks = types.SimpleNamespace(Plugin=Plugin)
    supybot.__dict__.update(
        utils=object(),
        plugins=object(),
        ircutils=object(),
        callbacks=callbacks,
        conf=types.SimpleNamespace(),
        ircmsgs=types.SimpleNamespace(privmsg=Mock()),
    )
    commands.__dict__.update(
        wrap=lambda function, _args: function,
        optional=lambda value: value,
    )
    i18n.__dict__["PluginInternationalization"] = lambda _name: (lambda value: value)

    previous = {name: sys.modules.get(name) for name in ("supybot", "supybot.commands", "supybot.i18n")}
    sys.modules["supybot"] = supybot
    sys.modules["supybot.commands"] = commands
    sys.modules["supybot.i18n"] = i18n
    try:
        spec = importlib.util.spec_from_file_location("pollinations_test_plugin", ROOT / "plugin.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, prior in previous.items():
            if prior is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prior


plugin_module = _load_plugin_module()
Pollinations = plugin_module.Pollinations


def test_tail_lines_returns_only_requested_tail(tmp_path):
    log = tmp_path / "channel.log"
    log.write_bytes(b"one\ntwo\nthree\nfour\n")

    assert Pollinations.tail_lines(str(log), 2) == ["three", "four"]


def test_tail_lines_reads_no_more_than_byte_cap(tmp_path, monkeypatch):
    log = tmp_path / "large.log"
    # One line longer than MAX_TAIL_BYTES, with no newline inside the tail
    # window, ensures the backward read loop is bounded by the byte cap rather
    # than by the requested line count.
    log.write_bytes(b"x" * (plugin_module.MAX_TAIL_BYTES + 100_000))
    original_open = open
    read_sizes = []

    class TrackingFile:
        def __init__(self, wrapped):
            self.wrapped = wrapped

        def __enter__(self):
            self.wrapped.__enter__()
            return self

        def __exit__(self, *args):
            return self.wrapped.__exit__(*args)

        def seek(self, *args):
            return self.wrapped.seek(*args)

        def tell(self):
            return self.wrapped.tell()

        def read(self, size=-1):
            read_sizes.append(size)
            return self.wrapped.read(size)

    monkeypatch.setattr("builtins.open", lambda *args, **kwargs: TrackingFile(original_open(*args, **kwargs)))

    Pollinations.tail_lines(str(log), 3)
    data_bytes_read = sum(size for size in read_sizes if size > 1)
    # The file is larger than the cap, so the read loop must stop once it
    # reaches the cap instead of slurping the whole file.
    assert data_bytes_read == plugin_module.MAX_TAIL_BYTES - 1
    assert data_bytes_read <= plugin_module.MAX_TAIL_BYTES


def test_context_line_setting_is_clamped():
    assert Pollinations._bounded_context_lines(-4) == 0
    assert Pollinations._bounded_context_lines(25) == 25
    assert Pollinations._bounded_context_lines(10**9) == plugin_module.MAX_CONTEXT_LINES
    assert Pollinations._bounded_context_lines("invalid") == 0


def test_image_request_streams_and_closes_without_reading_image_body():
    instance = object.__new__(Pollinations)
    instance.log = Mock()
    response = Mock(status_code=200, url="https://cdn.example/image.png")
    response.headers = {"Content-Type": "image/png"}
    instance.image_session = Mock()
    instance.image_session.get.return_value = response

    result = instance._generate_image("cat", {}, 30, "model", "", "")

    assert result == "https://cdn.example/image.png"
    assert instance.image_session.get.call_args.kwargs["stream"] is True
    response.close.assert_called_once_with()
    response.iter_content.assert_not_called()
    assert not response.text.called


def test_image_error_preview_is_bounded_and_response_closed():
    instance = object.__new__(Pollinations)
    instance.log = Mock()
    response = Mock(status_code=503, url="https://image.example/failed")
    response.headers = {"Content-Type": "text/plain"}
    response.iter_content.return_value = iter([b"x" * 1000, b"extra"])
    instance.image_session = Mock()
    instance.image_session.get.return_value = response

    result = instance._generate_image("cat", {}, 30, "model", "", "")

    assert result.startswith("image://Error:")
    response.close.assert_called_once_with()
    response.iter_content.assert_called_once_with(chunk_size=plugin_module.MAX_ERROR_BODY_BYTES)


def test_trigger_patterns_are_reused_and_cache_is_bounded():
    instance = object.__new__(Pollinations)
    instance.dict_lock = __import__("threading").Lock()
    instance._trigger_cache = __import__("collections").OrderedDict()

    first = instance._compile_triggers("#test", ["hello*", "*$botnick*"], "Bot")
    second = instance._compile_triggers("#test", ["hello*", "*$botnick*"], "Bot")

    assert first is second
    assert first[0].search("hello there")
    assert first[1].search("hey bot!")
    assert len(instance._trigger_cache) == 1
