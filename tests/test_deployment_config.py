from pathlib import Path

import yaml

from hindsight_deploy.app import get_compose_file, get_project_name
from hindsight_deploy.memory.lifecycle import MANIFEST_ROOT, load_manifests


def test_compose_profiles_exist_and_parse():
    for mode in ("basic", "production"):
        compose_file = get_compose_file(mode)
        assert compose_file.is_file()
        parsed = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
        assert "hindsight" in parsed["services"]


def test_production_uses_external_postgres_url():
    compose_file = get_compose_file("production")
    parsed = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    env = parsed["services"]["hindsight"]["environment"]
    assert "HINDSIGHT_API_DATABASE_URL" in env
    assert "HINDSIGHT_MODE" not in env
    assert "./init/001-enable-vector.sql:/docker-entrypoint-initdb.d/001-enable-vector.sql:ro" in parsed["services"]["db"]["volumes"]


def test_manifest_root_and_example_bank_are_portable():
    assert MANIFEST_ROOT.is_dir()
    banks = load_manifests(MANIFEST_ROOT)
    assert [b.bank_id for b in banks] == ["example-project"]
    assert (MANIFEST_ROOT / "default" / "seed.md").is_file()
    assert banks[0].seed_path == MANIFEST_ROOT / "default" / "seed.md"
    assert banks[0].seed_path.is_file()


def test_project_names_match_compose_files():
    assert get_project_name("basic") == "hindsight"
    assert get_project_name("production") == "hindsight-prod"


def test_compose_pins_a_released_image_tag():
    """A deployment must never fall back to `latest` silently."""
    for mode in ("basic", "production"):
        compose_file = get_compose_file(mode)
        parsed = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
        image = parsed["services"]["hindsight"]["image"]
        assert "HINDSIGHT_IMAGE_TAG" in image, f"{mode}: image is not tag-driven: {image}"
        assert ":latest}" not in image, f"{mode}: image must not default to latest: {image}"
        # A missing tag must fail closed, not fall back.
        assert ":?set HINDSIGHT_IMAGE_TAG" in image, (
            f"{mode}: a missing HINDSIGHT_IMAGE_TAG must fail closed: {image}"
        )


def test_production_llm_default_is_remote_not_the_profiled_sidecar():
    """DEP-01: the default LLM endpoint must not point at the profile-gated
    llama sidecar, because that container is not started by default."""
    compose_file = get_compose_file("production")
    parsed = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    env = parsed["services"]["hindsight"]["environment"]
    assert "http://llama:8080" not in str(env.get("HINDSIGHT_API_LLM_BASE_URL")), (
        "production default LLM base URL points at the optional llama sidecar"
    )


def test_compose_declares_resource_limits():
    """DEP-05: both profiles must bound CPU/memory."""
    for mode in ("basic", "production"):
        compose_file = get_compose_file(mode)
        parsed = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
        resources = parsed["services"]["hindsight"].get("deploy", {}).get("resources", {})
        assert resources.get("limits"), f"{mode}: no resource limits"


def test_compose_exposes_control_plane_access_key():
    """The Web UI (Control Plane) must be able to require an access key."""
    for mode in ("basic", "production"):
        compose_file = get_compose_file(mode)
        parsed = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
        env = parsed["services"]["hindsight"]["environment"]
        assert "HINDSIGHT_CP_ACCESS_KEY" in env, f"{mode}: no CP access key knob"


def test_compose_supports_digest_pinning():
    """DEP-02/03: the image reference must accept an immutable digest."""
    for mode in ("basic", "production"):
        compose_file = get_compose_file(mode)
        parsed = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
        image = parsed["services"]["hindsight"]["image"]
        assert "HINDSIGHT_IMAGE" in image, f"{mode}: no digest-capable image reference"
