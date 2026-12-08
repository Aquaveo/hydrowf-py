import pytest

from hydrowf.config import RUNNERS, ConfigError, Instance, config_path, instance

FILE = """
[profiles.default]
ogc_url = "https://file.example/ogc/"
registry_url = "https://file.example/registry"

[profiles.hpc]
ogc_url = "https://hpc.example/ogc"
runner = "hpc"
"""


def write(tmp_path, text=FILE):
    path = tmp_path / "config.toml"
    path.write_text(text)
    return path


def test_the_runners_are_cores():
    assert RUNNERS == ("argo", "hpc")


def test_the_default_profile_when_none_is_named(tmp_path):
    assert instance(path=write(tmp_path), env={}) == Instance(
        "https://file.example/ogc", "https://file.example/registry", None)    # no runner named: the instance says


def test_a_named_profile_by_argument_or_environment(tmp_path):
    path = write(tmp_path)
    expected = Instance("https://hpc.example/ogc", None, "hpc")
    assert instance("hpc", path=path, env={}) == expected
    assert instance(path=path, env={"HYDROWF_PROFILE": "hpc"}) == expected


def test_argument_beats_environment_beats_profile_field_by_field(tmp_path):
    env = {"HYDROWF_OGC_URL": "https://env.example/ogc", "HYDROWF_RUNNER": "hpc"}
    got = instance(path=write(tmp_path), env=env, runner="argo")
    assert got == Instance("https://env.example/ogc", "https://file.example/registry", "argo")


def test_the_login_settings(tmp_path):
    path = write(tmp_path, '[profiles.default]\nogc_url = "https://x/ogc"\n'
                           'issuer = "https://kc/realms/hydrowf/"\n')
    got = instance(path=path, env={"HYDROWF_CLIENT_ID": "hydrowf-py"})
    assert (got.issuer, got.client_id) == ("https://kc/realms/hydrowf", "hydrowf-py")


def test_no_file_needs_no_profile_when_the_values_are_given(tmp_path):
    got = instance(path=tmp_path / "missing.toml", env={"HYDROWF_OGC_URL": "http://localhost:8010/ogc"})
    assert got == Instance("http://localhost:8010/ogc", None, None)          # the runner: the instance says


def test_the_config_file_location(tmp_path):
    assert config_path({"HYDROWF_CONFIG": "/x/c.toml"}).as_posix() == "/x/c.toml"
    assert config_path({"XDG_CONFIG_HOME": "/xdg"}).as_posix() == "/xdg/hydrowf/config.toml"
    assert config_path({}).parts[-3:] == (".config", "hydrowf", "config.toml")


@pytest.mark.parametrize("kwargs, message", [
    ({}, "no OGC API URL: pass ogc_url, set HYDROWF_OGC_URL"),
    ({"ogc_url": "ftp://x/ogc"}, "ogc_url 'ftp://x/ogc' is not an http(s) URL"),
    ({"ogc_url": "https://x/ogc", "registry_url": "x/registry"}, "registry_url 'x/registry' is not an http(s) URL"),
    ({"ogc_url": "https://x/ogc", "runner": "slurm"}, "runner 'slurm' is not one of argo, hpc"),
    ({"ogc_url": "https://x/ogc", "issuer": "kc/realms/x"}, "issuer 'kc/realms/x' is not an http(s) URL"),
])
def test_missing_or_wrong_values(tmp_path, kwargs, message):
    with pytest.raises(ConfigError, match=message.replace("(", r"\(").replace(")", r"\)")):
        instance(path=tmp_path / "missing.toml", env={}, **kwargs)


def test_a_named_profile_must_exist(tmp_path):
    with pytest.raises(ConfigError, match=r"profile 'ciroh': there is no config file"):
        instance("ciroh", path=tmp_path / "missing.toml", env={})
    with pytest.raises(ConfigError, match=r"no profile 'ciroh' in .* \(it has: default, hpc\)"):
        instance("ciroh", path=write(tmp_path), env={})


@pytest.mark.parametrize("text, message", [
    ('[profiles.default]\nogc_url = "https://x"\norg_url = "y"\n',
     "unknown keys org_url .known: ogc_url, registry_url, runner, issuer, client_id."),
    ('[profiles.default]\nogc_url = 3\n', "ogc_url must be text"),
    ('[profiles.default\n', "can't be read"),
    ('profiles = "default"\n', "profiles is not a table"),
    ('[profiles]\ndefault = "x"\n', "profiles.default is not a table"),
])
def test_a_bad_file_is_refused(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        instance(path=write(tmp_path, text), env={})
