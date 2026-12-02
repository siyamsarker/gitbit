"""Tests for gitbit.config."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from gitbit.config import Config, GlobalConfig, load_config, validate_config
from gitbit.exceptions import ConfigError


class TestLoadConfig:
    def test_load_valid_config(self, config_file: str) -> None:
        cfg = load_config(config_file)
        assert isinstance(cfg, Config)
        assert len(cfg.repos) == 2
        assert cfg.repos[0].name == "RepoA"
        assert cfg.repos[1].name == "RepoB"

    def test_global_defaults_applied(self, config_file: str) -> None:
        cfg = load_config(config_file)
        assert cfg.global_config.parallel == 2
        assert cfg.global_config.timeout == 60

    @pytest.mark.parametrize("second", ["RepoA", "repoa", "REPOA"])
    def test_duplicate_names_rejected_case_insensitively(
        self, tmp_path: Path, sample_config_dict: dict, second: str
    ) -> None:
        # Names are directory names: on a case-insensitive file system
        # (default macOS APFS) 'RepoA' and 'repoa' are the same mirror.
        sample_config_dict["repos"][1]["name"] = second
        path = tmp_path / "dup.json"
        path.write_text(json.dumps(sample_config_dict))
        with pytest.raises(ConfigError, match=f"Duplicate repository name.*RepoA, {second}"):
            load_config(str(path))

    def test_missing_file_raises_config_error(self, tmp_path: Path) -> None:
        missing = str(tmp_path / "nonexistent.json")
        with pytest.raises(ConfigError, match="Config file not found"):
            load_config(missing)

    def test_invalid_json_raises_config_error(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.json"
        bad.write_text("{ not valid json }")
        with pytest.raises(ConfigError, match="Invalid JSON in config"):
            load_config(str(bad))

    def test_schema_violation_raises_config_error(self, tmp_path: Path) -> None:
        # parallel must be >= 1 and <= 32
        data = {
            "global": {"parallel": 999},
            "repos": [],
        }
        p = tmp_path / "cfg.json"
        p.write_text(json.dumps(data))
        with pytest.raises(ConfigError, match="Config validation failed"):
            load_config(str(p))

    def test_repo_missing_required_field_raises(self, tmp_path: Path) -> None:
        data = {"repos": [{"name": "Incomplete"}]}  # missing source and dest
        p = tmp_path / "cfg.json"
        p.write_text(json.dumps(data))
        with pytest.raises(ConfigError, match="Config validation failed"):
            load_config(str(p))

    def test_empty_repos_list(self, tmp_path: Path) -> None:
        data = {"repos": []}
        p = tmp_path / "cfg.json"
        p.write_text(json.dumps(data))
        cfg = load_config(str(p))
        assert cfg.repos == []

    def test_global_config_defaults_without_global_key(self, tmp_path: Path) -> None:
        data = {
            "repos": [{"name": "R", "source": "git@x.com:org/r.git", "dest": "git@y.com:org/r.git"}]
        }
        p = tmp_path / "cfg.json"
        p.write_text(json.dumps(data))
        cfg = load_config(str(p))
        # defaults should be applied
        assert cfg.global_config.parallel == 4
        assert cfg.global_config.timeout == 3600  # as migrate; 300 killed large clones


class TestAuthConfigExpansion:
    def test_private_key_tilde_expanded(self) -> None:
        from gitbit.config import AuthConfig

        auth = AuthConfig(type="ssh", private_key="~/some/key")
        assert not auth.private_key.startswith("~")
        assert auth.private_key == os.path.expanduser("~/some/key")

    def test_private_key_env_var_expanded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("KEYDIR", "/opt/keys")
        from gitbit.config import AuthConfig

        auth = AuthConfig(type="ssh", private_key="$KEYDIR/id_rsa")
        assert auth.private_key == "/opt/keys/id_rsa"

    def test_known_hosts_file_expanded_and_policy_validated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gitbit.config import AuthConfig

        monkeypatch.setenv("KHDIR", "/opt/ssh")
        auth = AuthConfig(type="ssh", known_hosts_file="$KHDIR/known_hosts")
        assert auth.known_hosts_file == "/opt/ssh/known_hosts"
        assert auth.ssh_host_key_policy == "accept-new"
        assert AuthConfig(type="ssh", known_hosts_file="~/kh").known_hosts_file == (
            os.path.expanduser("~/kh")
        )
        with pytest.raises(ValidationError):
            AuthConfig(type="ssh", ssh_host_key_policy="no")  # type: ignore[arg-type]

    def test_private_key_none_stays_none(self) -> None:
        from gitbit.config import AuthConfig

        auth = AuthConfig(type="ssh", private_key=None)
        assert auth.private_key is None


class TestGlobalConfigExpansion:
    def test_mirrors_dir_tilde_expanded(self) -> None:
        gc = GlobalConfig(mirrors_dir="~/.gitbit/mirrors")
        assert not gc.mirrors_dir.startswith("~")
        assert gc.mirrors_dir == os.path.expanduser("~/.gitbit/mirrors")

    def test_mirrors_dir_env_var_expanded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MIRRORBASE", "/data/mirrors")
        gc = GlobalConfig(mirrors_dir="$MIRRORBASE/repos")
        assert gc.mirrors_dir == "/data/mirrors/repos"


class TestValidateConfig:
    def _cfg(self, tmp_path: "Path", repos: list | None = None) -> "Config":
        """Build a minimal valid Config with mirrors_dir pointing at an existing tmp dir."""
        mirrors = tmp_path / "mirrors"
        mirrors.mkdir()
        return Config(
            **{
                "global": GlobalConfig(mirrors_dir=str(mirrors)),
                "repos": repos or [],
            }
        )

    def test_clean_config_returns_no_issues(self, tmp_path: "Path") -> None:
        cfg = self._cfg(tmp_path)
        assert validate_config(cfg) == []

    def test_missing_mirrors_dir_is_warning(self, tmp_path: "Path") -> None:
        from gitbit.config import Config, GlobalConfig

        cfg = Config(
            **{"global": GlobalConfig(mirrors_dir=str(tmp_path / "nonexistent")), "repos": []}
        )
        issues = validate_config(cfg)
        assert any(i.severity == "warning" and i.field == "mirrors_dir" for i in issues)

    def test_repo_names_differing_only_in_case_are_error(self, tmp_path: "Path") -> None:
        from gitbit.config import RepoConfig

        a = RepoConfig(name="Proj", source="git@x.com:a.git", dest="git@y.com:a.git")
        b = RepoConfig(name="proj", source="git@x.com:b.git", dest="git@y.com:b.git")
        issues = validate_config(self._cfg(tmp_path, repos=[a, b]))
        assert any(
            i.severity == "error" and "'proj'" in i.message and "case" in i.message for i in issues
        )

    def test_duplicate_repo_name_is_error(self, tmp_path: "Path") -> None:
        from gitbit.config import RepoConfig

        repo = RepoConfig(name="Dup", source="git@x.com:a.git", dest="git@y.com:a.git")
        cfg = self._cfg(tmp_path, repos=[repo, repo])
        issues = validate_config(cfg)
        assert any(i.severity == "error" and "Dup" in i.message for i in issues)

    def test_missing_https_token_env_is_error(
        self, tmp_path: "Path", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gitbit.config import AuthConfig, RepoConfig

        monkeypatch.delenv("MISSING_TOK", raising=False)
        repo = RepoConfig(
            name="R",
            source="https://x.com/r.git",
            dest="https://y.com/r.git",
            auth=AuthConfig(type="https", token_env="MISSING_TOK"),
        )
        cfg = self._cfg(tmp_path, repos=[repo])
        issues = validate_config(cfg)
        assert any(
            i.severity == "error" and "MISSING_TOK" in i.message and i.repo == "R" for i in issues
        )

    def test_set_https_token_env_passes(
        self, tmp_path: "Path", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gitbit.config import AuthConfig, RepoConfig

        monkeypatch.setenv("MY_TOK", "secret")
        repo = RepoConfig(
            name="R",
            source="https://x.com/r.git",
            dest="https://y.com/r.git",
            auth=AuthConfig(type="https", token_env="MY_TOK"),
        )
        cfg = self._cfg(tmp_path, repos=[repo])
        issues = [i for i in validate_config(cfg) if i.severity == "error"]
        assert issues == []

    def test_missing_ssh_key_file_is_error(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            auth=AuthConfig(type="ssh", private_key="/nonexistent/key"),
        )
        cfg = self._cfg(tmp_path, repos=[repo])
        issues = validate_config(cfg)
        assert any(
            i.severity == "error" and "private_key" in i.field and i.repo == "R" for i in issues
        )

    def test_missing_known_hosts_file_is_error(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            dest_auth=AuthConfig(type="ssh", known_hosts_file=str(tmp_path / "nope")),
        )
        issues = validate_config(self._cfg(tmp_path, repos=[repo]))
        assert [(i.severity, i.field, i.repo) for i in issues] == [
            ("error", "dest_auth.known_hosts_file", "R")
        ]
        assert "known_hosts file not found" in issues[0].message

    def test_existing_known_hosts_file_passes(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        known = tmp_path / "known_hosts"
        known.write_text("")
        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            auth=AuthConfig(type="ssh", ssh_host_key_policy="yes", known_hosts_file=str(known)),
        )
        assert validate_config(self._cfg(tmp_path, repos=[repo])) == []

    def test_untrusted_known_hosts_file_is_error(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        known = tmp_path / "known_hosts"
        known.write_text("")
        known.chmod(0o666)
        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            auth=AuthConfig(type="ssh", known_hosts_file=str(known)),
        )
        issues = validate_config(self._cfg(tmp_path, repos=[repo]))
        assert {(i.severity, i.field) for i in issues} == {
            ("error", "source_auth.known_hosts_file"),
            ("error", "dest_auth.known_hosts_file"),
        }
        assert "group- or world-writable" in issues[0].message

    def test_known_hosts_file_in_group_writable_ancestor_is_error(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        outer = tmp_path / "outer"
        (outer / "inner").mkdir(parents=True)
        known = outer / "inner" / "known_hosts"
        known.write_text("")
        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            dest_auth=AuthConfig(type="ssh", known_hosts_file=str(known)),
        )
        cfg = self._cfg(tmp_path, repos=[repo])
        outer.chmod(0o775)
        try:
            issues = validate_config(cfg)
        finally:
            outer.chmod(0o755)
        assert [(i.severity, i.field) for i in issues] == [("error", "dest_auth.known_hosts_file")]
        assert str(outer.resolve()) in issues[0].message

    def test_known_hosts_path_with_space_is_error(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        known = tmp_path / "known hosts"
        known.write_text("")
        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            source_auth=AuthConfig(type="ssh", known_hosts_file=str(known)),
        )
        issues = validate_config(self._cfg(tmp_path, repos=[repo]))
        assert [(i.severity, i.field) for i in issues] == [
            ("error", "source_auth.known_hosts_file")
        ]
        assert "because ssh would parse" in issues[0].message

    def test_explicit_accept_new_with_known_hosts_file_warns(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        known = tmp_path / "known_hosts"
        known.write_text("")
        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            dest_auth=AuthConfig(
                type="ssh", known_hosts_file=str(known), ssh_host_key_policy="accept-new"
            ),
        )
        issues = validate_config(self._cfg(tmp_path, repos=[repo]))
        assert [(i.severity, i.field) for i in issues] == [
            ("warning", "dest_auth.ssh_host_key_policy")
        ]
        assert "weakens" in issues[0].message

    def test_ca_bundle_others_can_replace_is_error(
        self, tmp_path: "Path", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Security audit (SEC1): a ca_bundle in a folder others can write was
        accepted (a known_hosts_file there was not), for both auth types."""
        from gitbit.config import AuthConfig, RepoConfig

        monkeypatch.setenv("TOK", "glpat-abcdef")
        shared = tmp_path / "shared"
        shared.mkdir()
        bundle = shared / "ca.pem"
        bundle.write_text("")
        repo = RepoConfig(
            name="R",
            source="https://x.example.com/r.git",
            dest="git@y.com:r.git",
            source_auth=AuthConfig(type="https", token_env="TOK", ca_bundle=str(bundle)),
            dest_auth=AuthConfig(type="ssh", ca_bundle=str(bundle)),
        )
        cfg = self._cfg(tmp_path, repos=[repo])
        assert validate_config(cfg) == []
        shared.chmod(0o777)
        try:
            issues = validate_config(cfg)
        finally:
            shared.chmod(0o755)
        assert [(i.severity, i.field, i.repo) for i in issues] == [
            ("error", "source_auth.ca_bundle", "R"),
            ("error", "dest_auth.ca_bundle", "R"),
        ]
        assert "of CA bundle" in issues[0].message and "writable" in issues[0].message
        bundle.unlink()
        issues = validate_config(cfg)
        assert "CA bundle not found" in issues[0].message

    def test_ca_bundle_and_token_problems_are_both_reported(
        self, tmp_path: "Path", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gitbit.config import AuthConfig, RepoConfig

        monkeypatch.delenv("NOPE", raising=False)
        repo = RepoConfig(
            name="R",
            source="https://x.example.com/r.git",
            dest="https://y.example.com/r.git",
            auth=AuthConfig(type="https", token_env="NOPE", ca_bundle=str(tmp_path / "no.pem")),
        )
        fields = [i.field for i in validate_config(self._cfg(tmp_path, repos=[repo]))]
        assert fields == [
            "source_auth.ca_bundle",
            "source_auth.token_env",
            "dest_auth.ca_bundle",
            "dest_auth.token_env",
        ]

    def test_ssh_key_path_ssh_would_expand_is_error(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        key = tmp_path / "id%h"
        key.write_text("")
        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            auth=AuthConfig(type="ssh", private_key=str(key)),
        )
        issues = validate_config(self._cfg(tmp_path, repos=[repo]))
        assert {(i.severity, i.field) for i in issues} == {
            ("error", "source_auth.private_key"),
            ("error", "dest_auth.private_key"),
        }
        assert "because ssh would parse" in issues[0].message

    def test_ssh_key_path_with_space_passes(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        (tmp_path / "Work Dir").mkdir()
        key = tmp_path / "Work Dir" / "id_rsa"
        key.write_text("")
        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            auth=AuthConfig(type="ssh", private_key=str(key)),
        )
        assert validate_config(self._cfg(tmp_path, repos=[repo])) == []

    def test_existing_ssh_key_file_passes(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        key = tmp_path / "id_rsa"
        key.write_text("fake key")
        repo = RepoConfig(
            name="R",
            source="git@x.com:r.git",
            dest="git@y.com:r.git",
            auth=AuthConfig(type="ssh", private_key=str(key)),
        )
        cfg = self._cfg(tmp_path, repos=[repo])
        issues = [i for i in validate_config(cfg) if i.severity == "error"]
        assert issues == []


class TestGitFollowRedirects:
    def test_defaults_off_and_parses(self) -> None:
        from gitbit.config import MigrationGlobal

        assert GlobalConfig().git_follow_redirects is False
        assert MigrationGlobal().git_follow_redirects is False
        assert GlobalConfig(git_follow_redirects=True).git_follow_redirects is True
        assert MigrationGlobal(git_follow_redirects=True).git_follow_redirects is True


class TestKeepExports:
    def test_default_and_values(self) -> None:
        from gitbit.config import MigrationGlobal

        assert MigrationGlobal().keep_exports == "last"
        for value in ("last", "all", "none"):
            assert MigrationGlobal(keep_exports=value).keep_exports == value

    @pytest.mark.parametrize("value", ["Last", "newest", "", None, 1, True, ["last"]])
    def test_anything_else_is_refused(self, value: object) -> None:
        from pydantic import ValidationError

        from gitbit.config import MigrationGlobal

        with pytest.raises(ValidationError, match="keep_exports"):
            MigrationGlobal(keep_exports=value)


class TestInsecureHttp:
    """S3: http:// is refused where HTTPS token auth applies, unless explicitly allowed."""

    HTTPS = {"type": "https", "token_env": "T"}

    @pytest.mark.parametrize(
        "fields",
        [
            {"source": "http://old.example.com/g/p.git", "auth": HTTPS},
            {"source": "HTTP://old.example.com/g/p.git", "source_auth": HTTPS},
            {"dest": "http://new.example.com/g/p.git", "auth": HTTPS},
            {"dest": "http://new.example.com/g/p.git", "dest_auth": HTTPS},
        ],
    )
    def test_http_with_token_auth_rejected(self, fields: dict) -> None:
        from gitbit.config import RepoConfig

        data = {
            "name": "R",
            "source": "https://old.example.com/g/p.git",
            "dest": "https://new.example.com/g/p.git",
            **fields,
        }
        with pytest.raises(ValidationError, match="allow_insecure_http"):
            RepoConfig.model_validate(data)
        assert RepoConfig.model_validate({**data, "allow_insecure_http": True})

    @pytest.mark.parametrize(
        "fields",
        [
            {"source": "http://old.example.com/g/p.git"},  # no auth at all
            {"source": "http://old.example.com/g/p.git", "auth": {"type": "ssh"}},
            # token auth only on the other side
            {"source": "http://old.example.com/g/p.git", "dest_auth": HTTPS},
        ],
    )
    def test_http_without_token_auth_on_that_side_allowed(self, fields: dict) -> None:
        from gitbit.config import RepoConfig

        data = {"name": "R", "source": "s", "dest": "https://new.example.com/g/p.git", **fields}
        assert RepoConfig.model_validate(data).allow_insecure_http is False

    def test_load_config_reports_http_error(self, tmp_path: Path) -> None:
        p = tmp_path / "repos.json"
        p.write_text(
            json.dumps(
                {
                    "repos": [
                        {
                            "name": "R",
                            "source": "http://old.example.com/g/p.git",
                            "dest": "https://new.example.com/g/p.git",
                            "auth": self.HTTPS,
                        }
                    ]
                }
            )
        )
        with pytest.raises(ConfigError, match="source URL uses http://"):
            load_config(str(p))

    def test_gitlab_server_http_rejected_unless_allowed(self) -> None:
        from gitbit.config import GitLabServerConfig

        with pytest.raises(ValidationError, match="allow_insecure_http"):
            GitLabServerConfig(url="http://gitlab.internal", token_env="T")
        server = GitLabServerConfig(
            url="http://gitlab.internal/", token_env="T", allow_insecure_http=True
        )
        assert server.url == "http://gitlab.internal"
        assert GitLabServerConfig(url="https://gitlab.internal", token_env="T")

    def test_gitlab_server_bad_port_rejected(self) -> None:
        from gitbit.config import GitLabServerConfig

        with pytest.raises(ValidationError, match="must be an http"):
            GitLabServerConfig(url="https://gitlab.internal:notaport", token_env="T")

    def test_token_never_sent_over_allowed_http(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Even with allow_insecure_http, git gets no token for an http:// remote."""
        import subprocess

        from gitbit.auth import child_env
        from gitbit.config import RepoConfig
        from gitbit.sync import _git_env

        monkeypatch.setenv("T", "glpat-never-over-http")
        repo = RepoConfig.model_validate(
            {
                "name": "R",
                "source": "http://old.example.com/g/p.git",
                "dest": "https://new.example.com/g/p.git",
                "auth": self.HTTPS,
                "allow_insecure_http": True,
            }
        )
        env = _git_env(repo, repo.get_source_auth(), repo.source)
        assert "glpat-never-over-http" not in env.values()
        result = subprocess.run(
            ["git", "credential", "fill"],
            input=f"url={repo.source}\n\n",
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode != 0
        assert "password=" not in result.stdout
        # The https side of the same repo still gets its token.
        assert _git_env(repo, repo.get_dest_auth(), repo.dest)["GITBIT_GIT_TOKEN"] == (
            "glpat-never-over-http"
        )
        assert child_env()  # allowlisted base is non-empty (PATH, HOME)


class TestRepoAndGlobalValidation:
    @pytest.mark.parametrize(
        "name", ["../escape", "a/b", ".hidden", "", "x\\y", "name\n", "name\nx", ".partial"]
    )
    def test_unsafe_repo_names_rejected(self, name: str) -> None:
        from pydantic import ValidationError

        from gitbit.config import RepoConfig

        with pytest.raises(ValidationError, match="invalid repo name"):
            RepoConfig(name=name, source="s", dest="d")

    @pytest.mark.parametrize("name", ["proj", "Test Project", "a.b-c_d@e+f", "9lives"])
    def test_safe_repo_names_accepted(self, name: str) -> None:
        from gitbit.config import RepoConfig

        assert RepoConfig(name=name, source="s", dest="d").name == name

    def test_source_and_dest_auth_fall_back_to_auth(self) -> None:
        from gitbit.config import AuthConfig, RepoConfig

        shared = AuthConfig(type="ssh")
        own = AuthConfig(type="https", token_env="T")
        repo = RepoConfig(name="r", source="s", dest="d", auth=shared, dest_auth=own)
        assert repo.get_source_auth() is shared
        assert repo.get_dest_auth() is own

    @pytest.mark.parametrize("pattern", ["^refs/x/*", "heads/*"])
    def test_bad_exclude_refs_rejected(self, pattern: str) -> None:
        from pydantic import ValidationError

        from gitbit.config import GlobalConfig

        with pytest.raises(ValidationError, match="must start with 'refs/'"):
            GlobalConfig(exclude_refs=[pattern])

    def test_custom_exclude_refs_accepted(self) -> None:
        from gitbit.config import GlobalConfig

        assert GlobalConfig(exclude_refs=["refs/x/*"]).exclude_refs == ["refs/x/*"]

    def test_default_exclude_refs(self) -> None:
        from gitbit.config import DEFAULT_EXCLUDED_REFS, GlobalConfig

        assert GlobalConfig().exclude_refs == list(DEFAULT_EXCLUDED_REFS)


class TestValidateConfigNewChecks:
    def _cfg(self, tmp_path: "Path", repo) -> "object":
        from gitbit.config import Config, GlobalConfig

        return Config(**{"global": GlobalConfig(mirrors_dir=str(tmp_path)), "repos": [repo]})

    def test_https_without_token_env_is_error(self, tmp_path: "Path") -> None:
        from gitbit.config import AuthConfig, RepoConfig

        repo = RepoConfig(
            name="R",
            source="https://x/r.git",
            dest="https://y/r.git",
            dest_auth=AuthConfig(type="https"),
        )
        issues = validate_config(self._cfg(tmp_path, repo))
        assert any(i.field == "dest_auth.token_env" and i.severity == "error" for i in issues)

    def test_source_and_dest_auth_both_checked(
        self, tmp_path: "Path", monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gitbit.config import AuthConfig, RepoConfig

        monkeypatch.delenv("OLD_T", raising=False)
        monkeypatch.delenv("NEW_T", raising=False)
        repo = RepoConfig(
            name="R",
            source="https://x/r.git",
            dest="https://y/r.git",
            source_auth=AuthConfig(type="https", token_env="OLD_T"),
            dest_auth=AuthConfig(type="https", token_env="NEW_T"),
        )
        fields = {i.field for i in validate_config(self._cfg(tmp_path, repo))}
        assert {"source_auth.token_env", "dest_auth.token_env"} <= fields

    def test_credentials_in_url_rejected_before_validate(self) -> None:
        """S5: no Config with a credential URL can exist, so validate needs no check of its own."""
        from gitbit.config import RepoConfig

        with pytest.raises(ValidationError, match="token_env"):
            RepoConfig(name="R", source="https://oauth2:tok@x/r.git", dest="git@y:r.git")


# Token-like secret used in every S5 case below; it must never be echoed back.
_SECRET = "glpat-S5secretVALUE"


class TestCredentialsInUrls:
    """S5: credentials in a source/dest URL are rejected when the config is loaded."""

    @pytest.mark.parametrize(
        "url",
        [
            f"https://oauth2:{_SECRET}@gitlab.example.com/g/p.git",  # user:password
            f"https://{_SECRET}@gitlab.example.com/g/p.git",  # token as the user name
            f"https://{_SECRET}:@gitlab.example.com/g/p.git",  # token, empty password
            f"https://u:{_SECRET}?x@gitlab.example.com/g/p.git",  # '?' in the password
            f"https://u:{_SECRET}#x@gitlab.example.com/g/p.git",  # '#' in the password
            f"HTTPS://oauth2:{_SECRET}@gitlab.example.com/g/p.git",  # scheme case
            f"http://oauth2:{_SECRET}@gitlab.example.com/g/p.git",
            f"ssh://git:{_SECRET}@gitlab.example.com/g/p.git",  # ssh with a password
            f"git+ssh://git:{_SECRET}@gitlab.example.com/g/p.git",
        ],
    )
    @pytest.mark.parametrize("side", ["source", "dest"])
    def test_rejected_without_echoing_the_secret(self, url: str, side: str) -> None:
        from gitbit.config import RepoConfig, format_validation_error

        data = {"name": "R", "source": "git@h:g/p.git", "dest": "git@h:g/q.git", side: url}
        with pytest.raises(ValidationError) as exc:
            RepoConfig.model_validate(data)
        text = format_validation_error(exc.value)
        assert side in text
        assert "token_env" in text or "password" in text
        assert _SECRET not in text
        assert "input_value" not in text

    @pytest.mark.parametrize(
        "url",
        [
            "https://gitlab.example.com/g/p.git",
            "https://gitlab.example.com:8443/g/p.git",
            "https://gitlab.example.com/g/user@corp/p.git",  # '@' in the path, not userinfo
            "http://gitlab.example.com/g/p.git",
            "ssh://git@gitlab.example.com/g/p.git",  # a user name is not a secret
            "ssh://git@gitlab.example.com:2222/g/p.git",
            "git+ssh://git@gitlab.example.com/g/p.git",
            "git@gitlab.example.com:g/p.git",  # scp-like
            "gitlab.example.com:g/p.git",
            "/srv/git/p.git",
            "file:///srv/git/p.git",
        ],
    )
    def test_urls_without_secrets_accepted(self, url: str) -> None:
        from gitbit.config import RepoConfig

        assert RepoConfig(name="R", source=url, dest=url).source == url

    def test_load_config_message_names_field_and_hides_secret(self, tmp_path: Path) -> None:
        p = tmp_path / "repos.json"
        p.write_text(
            json.dumps(
                {
                    "repos": [
                        {
                            "name": "R",
                            "source": "git@h:g/p.git",
                            "dest": f"https://oauth2:{_SECRET}@new.example.com/g/p.git",
                        }
                    ]
                }
            )
        )
        with pytest.raises(ConfigError) as exc:
            load_config(str(p))
        message = str(exc.value)
        assert "repos.0.dest" in message
        assert "token_env" in message
        assert _SECRET not in message
        assert "input_value" not in message

    def test_model_level_error_does_not_echo_other_fields(self, tmp_path: Path) -> None:
        """pydantic reports a model validator's whole input dict; gitbit never prints it."""
        p = tmp_path / "repos.json"
        p.write_text(
            json.dumps(
                {
                    "repos": [
                        {
                            "name": "R",
                            "source": f"http://old.example.com/{_SECRET}/p.git",
                            "dest": "https://new.example.com/g/p.git",
                            "auth": {"type": "https", "token_env": "T"},
                        }
                    ]
                }
            )
        )
        with pytest.raises(ConfigError, match="allow_insecure_http") as exc:
            load_config(str(p))
        assert _SECRET not in str(exc.value)

    @pytest.mark.parametrize(
        "url",
        [
            "--upload-pack=touch /tmp/pwned",  # would be parsed as a git option
            "-oProxyCommand=touch /tmp/pwned",
            "-",
            "ext::sh -c touch% /tmp/pwned",  # git's ext transport runs a command
            "EXT::sh -c id",
            "Ext::sh",
            "fd::3",  # git's fd transport talks over inherited file descriptors
            "FD::3,4",
        ],
    )
    @pytest.mark.parametrize("side", ["source", "dest"])
    def test_option_like_and_command_transport_urls_rejected(self, url: str, side: str) -> None:
        """S6(a): values git would read as options, or ext::/fd:: transports, never load."""
        from gitbit.config import RepoConfig

        data = {"name": "R", "source": "git@h:g/p.git", "dest": "git@h:g/q.git", side: url}
        with pytest.raises(ValidationError, match=side):
            RepoConfig.model_validate(data)

    def test_load_config_rejects_option_like_url(self, tmp_path: Path) -> None:
        p = tmp_path / "repos.json"
        p.write_text(
            json.dumps({"repos": [{"name": "R", "source": "-oProxyCommand=x", "dest": "d"}]})
        )
        with pytest.raises(ConfigError, match="repos.0.source") as exc:
            load_config(str(p))
        assert "'-'" in str(exc.value)

    @pytest.mark.parametrize(
        "url",
        [
            f" https://u:{_SECRET}@h/x",  # urlparse strips leading spaces / C0
            f"\x01https://u:{_SECRET}@h/x",
            f"ht\ttps://u:{_SECRET}@h/x",  # urlparse removes tab, CR, LF
            f"https:\t//u:{_SECRET}@h/x",
            f"https://u:{_SECRET}@h/x ",
            f"\nhttps://u:{_SECRET}@h/x",
            "https://h/x\r",
            "https://h/\x9bx",  # C1
            "https://h/\x7fx",  # DEL
            "https://h/​x",  # zero-width space (Unicode format character)
            "https://h/a b",  # whitespace inside a URL
            "git@h:g/a b.git",
            "/srv/a\tb.git",
        ],
    )
    @pytest.mark.parametrize("side", ["source", "dest"])
    def test_whitespace_and_control_characters_rejected(self, url: str, side: str) -> None:
        """D1: parsers strip or drop these, so 'https://' may not be where it seems."""
        from gitbit.config import RepoConfig, format_validation_error

        data = {"name": "R", "source": "git@h:g/p.git", "dest": "git@h:g/q.git", side: url}
        with pytest.raises(ValidationError) as exc:
            RepoConfig.model_validate(data)
        text = format_validation_error(exc.value)
        assert side in text and _SECRET not in text

    def test_spaces_inside_a_local_path_accepted(self) -> None:
        from gitbit.config import RepoConfig

        assert RepoConfig(name="R", source="/srv/my repos/p.git", dest="d").source.endswith(".git")

    @pytest.mark.parametrize(
        "url",
        [
            f"https::https://{_SECRET}@h/x.git",  # remote-helper syntax around a real URL
            "HtTpS::https://h/x",
            "ssh::ssh://h/x",
            "foo::bar",
            "git-remote+x.y::z",
        ],
    )
    def test_transport_helper_syntax_rejected(self, url: str) -> None:
        from gitbit.config import RepoConfig, format_validation_error

        with pytest.raises(ValidationError) as exc:
            RepoConfig(name="R", source=url, dest="git@h:g/p.git")
        text = format_validation_error(exc.value)
        assert "'<transport>::'" in text and _SECRET not in text

    @pytest.mark.parametrize(
        "url",
        [
            f" https://u:{_SECRET}@gitlab.example.com",
            f"ht\ttps://u:{_SECRET}@gitlab.example.com",
            f"https://u:{_SECRET}@gitlab.exa\nmple.com",
            f"\x01https://u:{_SECRET}@gitlab.example.com",
            "https://gitlab.exa\tmple.com",
            "https://gitlab.example.com ",
        ],
    )
    def test_server_url_whitespace_and_controls_rejected(self, url: str) -> None:
        """D1: such a URL used to load, and the API client then sent Basic auth."""
        from gitbit.config import GitLabServerConfig, format_validation_error

        with pytest.raises(ValidationError) as exc:
            GitLabServerConfig(url=url, token_env="T")
        assert _SECRET not in format_validation_error(exc.value)

    @pytest.mark.parametrize(
        "url, reason", [("-https://h", "'-'"), ("ext::sh -c x", "'<transport>::'")]
    )
    def test_server_url_problems_have_accurate_messages(self, url: str, reason: str) -> None:
        from gitbit.config import GitLabServerConfig

        with pytest.raises(ValidationError, match=reason) as exc:
            GitLabServerConfig(url=url, token_env="T")
        assert "credentials" not in str(exc.value)

    @pytest.mark.parametrize(
        "url", ["https://h/ext::x.git", "/srv/fd::3", "git@h:ext::p.git", "a-b/c", "x-"]
    )
    def test_transport_names_elsewhere_in_url_accepted(self, url: str) -> None:
        from gitbit.config import RepoConfig

        assert RepoConfig(name="R", source=url, dest=url).dest == url

    def test_migration_server_url_errors_hide_credentials(self, tmp_path: Path) -> None:
        from gitbit.config import load_migration_config

        server = {"url": f"https://u:{_SECRET}@gitlab.example.com:bad", "token_env": "T"}
        p = tmp_path / "migrate.json"
        p.write_text(
            json.dumps(
                {"gitlab": {"source": server, "dest": {"url": "https://n", "token_env": "U"}}}
            )
        )
        with pytest.raises(ConfigError, match="token_env") as exc:
            load_migration_config(str(p))
        assert _SECRET not in str(exc.value)
        assert "input_value" not in str(exc.value)


class TestDefaultPathsExpanded:
    def test_default_mirrors_dir_is_expanded(self) -> None:
        """Regression: the default used to stay a literal '~/.gitbit/mirrors'."""
        from gitbit.config import GlobalConfig

        assert GlobalConfig().mirrors_dir == os.path.expanduser("~/.gitbit/mirrors")
        assert "~" not in GlobalConfig().mirrors_dir

    def test_default_work_dir_is_expanded(self) -> None:
        from gitbit.config import MigrationGlobal

        assert MigrationGlobal().work_dir == os.path.expanduser("~/.gitbit/migration")


class TestConfiguredPathsResolvedOnce:
    """Configured directories are canonicalised at load time (fsutil.resolve_trusted)."""

    def _link(self, tmp_path: Path) -> Path:
        (tmp_path / "disk").mkdir()
        (tmp_path / "data").symlink_to(tmp_path / "disk", target_is_directory=True)
        return tmp_path / "data"

    def test_mirrors_dir_through_own_link(self, tmp_path: Path) -> None:
        link = self._link(tmp_path)
        cfg = GlobalConfig(mirrors_dir=str(link / "lk" / ".." / "mirrors"))
        assert cfg.mirrors_dir == str(tmp_path / "disk" / "mirrors")

    def test_work_dir_and_its_mirrors_through_own_link(self, tmp_path: Path) -> None:
        from gitbit.config import MigrationGlobal

        g = MigrationGlobal(work_dir=str(self._link(tmp_path) / "migration"))
        assert g.work_dir == str(tmp_path / "disk" / "migration")
        assert g.mirrors_dir == str(tmp_path / "disk" / "migration" / "mirrors")

    def test_symlinked_home_default(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOME", str(self._link(tmp_path)))
        assert GlobalConfig().mirrors_dir == str(tmp_path / "disk" / ".gitbit" / "mirrors")

    def test_untrusted_link_refused_at_load(self, tmp_path: Path, mocker) -> None:
        from gitbit.exceptions import UnsafePathError

        link = self._link(tmp_path)
        shared = tmp_path
        shared.chmod(0o777)  # another user could have replaced 'data'
        try:
            data = {"global": {"mirrors_dir": str(link / "mirrors")}, "repos": []}
            path = tmp_path / "disk" / "c.json"
            path.write_text(json.dumps(data))
            with pytest.raises(UnsafePathError, match="writable by other users"):
                load_config(str(path))
        finally:
            shared.chmod(0o700)

    def test_is_gitbit_owned(self, tmp_path: Path) -> None:
        from gitbit.config import gitbit_home, is_gitbit_owned

        home = gitbit_home()
        assert home == os.path.join(os.path.expanduser("~"), ".gitbit")
        assert is_gitbit_owned(home) and is_gitbit_owned(os.path.join(home, "mirrors"))
        assert not is_gitbit_owned(home + "-other")
        assert not is_gitbit_owned(str(tmp_path / "mirrors"))


class TestMigrationConfig:
    def _data(self, **overrides) -> dict:
        data = {
            "gitlab": {
                "source": {"url": "https://old.example.com/", "token_env": "A"},
                "dest": {
                    "url": "https://new.example.com",
                    "token_env": "B",
                    "ca_bundle": "~/ca.pem",
                },
            },
            "projects": [{"source_path": "/g/sub/app/"}],
        }
        data.update(overrides)
        return data

    def _write(self, tmp_path: Path, data) -> str:
        p = tmp_path / "migrate.json"
        p.write_text(data if isinstance(data, str) else json.dumps(data))
        return str(p)

    def test_load_and_derived_values(self, tmp_path: Path) -> None:
        from gitbit.config import load_migration_config

        cfg = load_migration_config(self._write(tmp_path, self._data()))
        project = cfg.projects[0]
        assert project.source_path == "g/sub/app"
        assert project.target_path == "g/sub/app"
        assert project.name == "g__sub__app"
        assert project.wiki is True and project.lfs is False
        assert cfg.gitlab.source.url == "https://old.example.com"
        assert cfg.gitlab.dest.ca_bundle == os.path.expanduser("~/ca.pem")
        assert cfg.gitlab.dest.git_url("g/a") == "https://new.example.com/g/a.git"
        auth = cfg.gitlab.dest.auth()
        assert auth.type == "https" and auth.token_env == "B" and auth.username == "oauth2"
        assert cfg.global_config.parallel == 2
        assert cfg.global_config.mirrors_dir.endswith(os.path.join("migration", "mirrors"))

    def test_server_ca_bundle_others_can_replace_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Security audit (SEC1): migrate.json's ca_bundle reaches requests (API)
        and git (GIT_SSL_CAINFO); both refuse one in a folder others can write."""
        from gitbit.auth import build_auth_env
        from gitbit.config import load_migration_config
        from gitbit.exceptions import AuthError, GitLabAPIError
        from gitbit.gitlab_api import client_for

        monkeypatch.setenv("A", "glpat-source")
        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / "ca.pem").write_text("")
        data = self._data()
        data["gitlab"]["source"]["ca_bundle"] = str(shared / "ca.pem")
        cfg = load_migration_config(self._write(tmp_path, data))
        source = cfg.gitlab.source
        shared.chmod(0o777)
        try:
            with pytest.raises(GitLabAPIError, match="directory .* of CA bundle"):
                client_for(source)
            with pytest.raises(AuthError, match="directory .* of CA bundle"):
                build_auth_env(source.auth(), {}, url=source.git_url("g/a"))
        finally:
            shared.chmod(0o755)
        assert client_for(source)._session.verify == str((shared / "ca.pem").resolve())

    def test_allowed_redirect_hosts(self, tmp_path: Path) -> None:
        from gitbit.config import load_migration_config

        cfg = load_migration_config(self._write(tmp_path, self._data()))
        assert cfg.gitlab.source.allowed_redirect_hosts == []
        data = self._data()
        data["gitlab"]["source"]["allowed_redirect_hosts"] = [" MinIO.Internal ", "10.0.0.5"]
        cfg = load_migration_config(self._write(tmp_path, data))
        assert cfg.gitlab.source.allowed_redirect_hosts == ["minio.internal", "10.0.0.5"]

    @pytest.mark.parametrize(
        "entry",
        [
            "",
            "https://minio.internal",
            "minio.internal/x",
            "u@minio",
            "a b",
            "minio.internal:9000",
            "[::1]",
            "::1",
            "minio.internal?x",
            "minio.internal#x",
            "min\u00edo.internal",
        ],
    )
    def test_bad_allowed_redirect_host(self, tmp_path: Path, entry: str) -> None:
        from gitbit.config import load_migration_config

        data = self._data()
        data["gitlab"]["dest"]["allowed_redirect_hosts"] = [entry]
        with pytest.raises(ConfigError, match="allowed_redirect_hosts"):
            load_migration_config(self._write(tmp_path, data))

    @pytest.mark.parametrize("url", ["ftp://x.com", "https://", "https://u:p@x.com"])
    def test_bad_server_url(self, tmp_path: Path, url: str) -> None:
        from gitbit.config import load_migration_config

        data = self._data()
        data["gitlab"]["source"]["url"] = url
        with pytest.raises(ConfigError, match="validation failed"):
            load_migration_config(self._write(tmp_path, data))

    @pytest.mark.parametrize("path", ["app", "g/../x", "g/a b", "-g/a", "g/a\n", "g/.wikis"])
    def test_bad_project_path(self, tmp_path: Path, path: str) -> None:
        from gitbit.config import load_migration_config

        with pytest.raises(ConfigError, match="invalid project path"):
            load_migration_config(
                self._write(tmp_path, self._data(projects=[{"source_path": path}]))
            )

    def test_names_differing_only_in_case_rejected(self, tmp_path: Path) -> None:
        # Both would use the same mirror directory on a case-insensitive
        # file system (default macOS APFS).
        from gitbit.config import load_migration_config

        data = self._data(
            projects=[
                {"source_path": "g/App", "dest_path": "h/one"},
                {"source_path": "g/app", "dest_path": "h/two"},
            ]
        )
        with pytest.raises(ConfigError, match="Duplicate project name.*g__App, g__app"):
            load_migration_config(self._write(tmp_path, data))

    def test_duplicates_rejected(self, tmp_path: Path) -> None:
        from gitbit.config import load_migration_config

        dup_src = self._data(
            projects=[
                {"source_path": "g/a"},
                {"source_path": "g/a", "dest_path": "h/a"},
            ]
        )
        with pytest.raises(ConfigError, match="Duplicate project name.*: g__a, g__a"):
            load_migration_config(self._write(tmp_path, dup_src))
        dup_dst = self._data(
            projects=[
                {"source_path": "g/a"},
                {"source_path": "h/a", "dest_path": "g/a"},
            ]
        )
        with pytest.raises(ConfigError, match="Duplicate project target path.*: g/a, g/a"):
            load_migration_config(self._write(tmp_path, dup_dst))

    def test_target_paths_differing_in_case_are_duplicates(self, tmp_path: Path) -> None:
        """Security audit (SEC1): GitLab paths are case-insensitive, so 'g/App' and
        'g/app' are one project; run in parallel, the later import replaced the
        project the other had finished."""
        from gitbit.config import load_migration_config

        data = self._data(
            projects=[
                {"source_path": "g/app", "dest_path": "g/App"},
                {"source_path": "g/other", "dest_path": "g/app"},
                {"source_path": "g/x", "dest_path": "h/x"},
            ]
        )
        with pytest.raises(
            ConfigError,
            match=r"Duplicate project target path \(compared ignoring case: GitLab paths are "
            r"case-insensitive\): g/App, g/app$",
        ):
            load_migration_config(self._write(tmp_path, data))

    def test_missing_and_invalid_files(self, tmp_path: Path) -> None:
        from gitbit.config import load_migration_config

        with pytest.raises(ConfigError, match="not found"):
            load_migration_config(str(tmp_path / "nope.json"))
        with pytest.raises(ConfigError, match="Invalid JSON"):
            load_migration_config(self._write(tmp_path, "{"))


class TestExampleConfigs:
    """The example files shipped in the repo must always match the schema."""

    ROOT = Path(__file__).resolve().parents[1]

    def test_repos_example_is_valid(self) -> None:
        cfg = load_config(str(self.ROOT / "repos.example.json"))
        repo_b = cfg.repos[1]
        assert repo_b.get_source_auth().token_env == "OLD_GITLAB_TOKEN"
        assert repo_b.get_dest_auth().token_env == "NEW_GITLAB_TOKEN"

    def test_migrate_example_is_valid(self) -> None:
        from gitbit.config import load_migration_config

        cfg = load_migration_config(str(self.ROOT / "migrate.example.json"))
        assert [p.target_path for p in cfg.projects] == [
            "backend/billing-service",
            "mobile/rider-app",
            "platform/new-name",
        ]
        assert cfg.projects[1].lfs is True and cfg.projects[2].wiki is False


class TestUnknownKeys:
    """Audit M5: a misspelt key (e.g. 'dest_auht') used to be ignored silently, so the
    repository fell back to other credentials. Unknown keys are now an error that names
    the key's path and never prints a value."""

    SECRET = "glpat-UNKNOWN-KEY-SECRET"

    def _repos(self, tmp_path: Path, data: dict) -> str:
        path = tmp_path / "repos.json"
        path.write_text(json.dumps(data))
        return str(path)

    @staticmethod
    def _repo(**extra: object) -> dict:
        return {"name": "R", "source": "git@h:o/r.git", "dest": "git@b:o/r.git", **extra}

    @pytest.mark.parametrize(
        "data, where",
        [
            ({"repos": [], "gloabl": {}}, "gloabl"),
            ({"global": {"paralel": 2}, "repos": []}, "global.paralel"),
            ({"repos": [_repo(dest_auht={"type": "ssh"})]}, "repos.0.dest_auht"),
            (
                {"repos": [_repo(auth={"type": "https", "token_evn": "X"})]},
                "repos.0.auth.token_evn",
            ),
        ],
    )
    def test_repos_json_unknown_key_is_an_error(self, tmp_path: Path, data, where: str) -> None:
        with pytest.raises(ConfigError) as e:
            load_config(self._repos(tmp_path, data))
        assert where in str(e.value)
        assert "unknown setting" in str(e.value)

    def test_value_of_an_unknown_key_is_never_printed(self, tmp_path: Path) -> None:
        data = {"repos": [self._repo(dest_token=self.SECRET)]}
        with pytest.raises(ConfigError) as e:
            load_config(self._repos(tmp_path, data))
        assert "repos.0.dest_token" in str(e.value)
        assert self.SECRET not in str(e.value)

    def test_global_verbose_is_still_accepted(self, tmp_path: Path) -> None:
        # Documented by older versions (it has no effect); existing configs keep loading.
        cfg = load_config(self._repos(tmp_path, {"global": {"verbose": True}, "repos": []}))
        assert cfg.repos == []

    @pytest.mark.parametrize(
        "change, where",
        [
            ({"globl": {}}, "globl"),
            ({"global": {"work_dri": "/x"}}, "global.work_dri"),
            ({"gitlab": {"source": {"tokn_env": "A"}}}, "gitlab.source.tokn_env"),
            ({"gitlab": {"extra": {}}}, "gitlab.extra"),
            ({"projects": [{"source_path": "g/p", "dest_pth": "g/q"}]}, "projects.0.dest_pth"),
        ],
    )
    def test_migrate_json_unknown_key_is_an_error(self, tmp_path: Path, change, where) -> None:
        from gitbit.config import load_migration_config

        data: dict = {
            "gitlab": {
                "source": {"url": "https://a.example", "token_env": "A"},
                "dest": {"url": "https://b.example", "token_env": "B"},
            },
            "projects": [],
        }
        for key, value in change.items():
            if key == "gitlab":
                for side, fields in value.items():
                    data["gitlab"].setdefault(side, {}).update(fields)
            else:
                data[key] = value
        path = tmp_path / "migrate.json"
        path.write_text(json.dumps(data))
        with pytest.raises(ConfigError) as e:
            load_migration_config(str(path))
        assert where in str(e.value)
        assert "unknown setting" in str(e.value)
