"""Local inflection must preserve morphology and never expose generator errors."""

import subprocess

import pytest

from app import morph


@pytest.fixture
def generator(monkeypatch, tmp_path):
    binary = tmp_path / "tat.autogen.bin"
    binary.touch()
    monkeypatch.setattr(morph, "_generator_binary", lambda: binary)
    monkeypatch.setattr(morph, "_executable", lambda: "/usr/bin/lt-proc")
    return binary


@pytest.mark.parametrize("surface,expected", [
    ("бәндәгә", "кешегә"), ("Бәндәгә", "Кешегә"), ("БӘНДӘГӘ", "КЕШЕГӘ"),
])
def test_generator_transfers_exact_tags_and_capitalization(generator, monkeypatch, surface, expected):
    def run(command, **kwargs):
        assert command == ["/usr/bin/lt-proc", "-g", str(generator)]
        assert kwargs["input"] == "^кеше<n><dat>$"
        assert kwargs["timeout"] == 5
        return subprocess.CompletedProcess(command, 0, "кешегә", "")

    monkeypatch.setattr(morph.subprocess, "run", run)
    assert morph.generate_form("кеше", "n", ["<dat>"], surface=surface) == expected


@pytest.mark.parametrize("output", ["#кеше", "@кеше", "*кеше", "кеше/кешеләр", "кеше\nкешеләр", "кеше!", "", "^кеше<n>$"])
def test_generator_rejects_unsupported_and_malformed_output(generator, monkeypatch, output):
    monkeypatch.setattr(morph.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, output, ""))
    assert morph.generate_form("кеше", "n", ["<nom>"]) is None


@pytest.mark.parametrize("lemma,pos,tags", [
    ("кеше$^бала", "n", []), ("кеше бала", "n", []), ("кеше", "n>$^", []),
    ("кеше", "n", ["<nom>$"]), ("кеше", "n", ["<nom><pl>"]),
    ("кеше", "n", "<nom>"), ("кеше", "n", [None]),
])
def test_generator_rejects_lexical_stream_injection_before_running(generator, monkeypatch, lemma, pos, tags):
    def unexpected(*args, **kwargs):
        pytest.fail("Malformed lexical input must not reach lt-proc")

    monkeypatch.setattr(morph.subprocess, "run", unexpected)
    assert morph.generate_form(lemma, pos, tags) is None


def test_generator_unavailable_and_timeout_are_nonfatal(generator, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 5)

    monkeypatch.setattr(morph.subprocess, "run", timeout)
    assert morph.generate_form("кеше", "n", ["<nom>"]) is None
    monkeypatch.setattr(morph, "_generator_binary", lambda: None)
    assert morph.generate_form("кеше", "n", ["<nom>"]) is None


def test_generator_is_paired_with_selected_analyzer(monkeypatch, tmp_path):
    analyzer = tmp_path / "tat.automorf.bin"
    analyzer.touch()
    generator = tmp_path / "tat.autogen.bin"
    monkeypatch.setattr(morph, "_binary", lambda: analyzer)
    assert morph._generator_binary() is None
    generator.touch()
    assert morph._generator_binary() == generator


@pytest.mark.parametrize("lemma,pos,tags,surface,expected", [
    ("урындык", "n", ["<loc>"], "Креслода", "Урындыкта"),
    ("кеше", "n", ["<pl>", "<dat>"], "бәндәләргә", "кешеләргә"),
    ("бик", "adv", [], "Гаять", "Бик"),
    ("матур", "adj", [], "КҮРКӘМ", "МАТУР"),
])
def test_installed_tatar_generator_inflects_without_guessing(lemma, pos, tags, surface, expected):
    if morph._generator_binary() is None or morph._executable() is None:
        pytest.skip("Local Tatar Apertium generator is not installed")
    assert morph.generate_form(lemma, pos, tags, surface=surface) == expected
