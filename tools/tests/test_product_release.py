from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tools.product_release import (
    ProductName,
    ReleaseContractError,
    load_products,
    set_version,
    verify_release,
)
from tools.verify_product_artifacts import verify_product_artifact

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("name", ["web", "desktop"])
def test_current_release_contract_accepts_only_its_own_tag(name: ProductName) -> None:
    product = load_products()[name]
    tag = f"{name}-v{product.version}"
    assert verify_release(name, tag) == tag
    other = "desktop" if name == "web" else "web"
    for invalid in (f"{other}-v{product.version}", f"{name}-{product.version}", tag + ".1"):
        with pytest.raises(ReleaseContractError):
            verify_release(name, invalid)


def test_set_version_updates_only_the_selected_product_train(tmp_path: Path) -> None:
    for relative in (
        "release/products.json",
        "apps/web/package.json",
        "apps/desktop/package.json",
        "apps/desktop/src-tauri/tauri.conf.json",
        "apps/desktop/src-tauri/Cargo.toml",
        "Cargo.lock",
    ):
        source = ROOT / relative
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)

    lock = tmp_path / "Cargo.lock"
    original = lock.read_bytes()
    set_version("web", "0.2.1", tmp_path)
    assert verify_release("web", "web-v0.2.1", tmp_path) == "web-v0.2.1"
    assert lock.read_bytes() == original
    next_version = (
        "0.3.0-beta.1" if load_products()["desktop"].version != "0.3.0-beta.1" else "0.3.0"
    )
    set_version("desktop", next_version, tmp_path)

    assert verify_release("desktop", None, tmp_path) == f"desktop-v{next_version}"
    assert verify_release("web", None, tmp_path) == "web-v0.2.1"
    lock.write_bytes(original)
    with pytest.raises(ReleaseContractError, match=r"Cargo\.lock"):
        verify_release("desktop", None, tmp_path)


@pytest.mark.parametrize("product", ["web", "desktop"])
def test_artifact_verifier_accepts_only_owned_modules(product: ProductName, tmp_path: Path) -> None:
    release = json.loads((ROOT / "release/products.json").read_text(encoding="utf-8"))
    output = tmp_path / release["products"][product]["frontend_output"]
    output.mkdir(parents=True)
    required = {
        "web": [
            "src/product/web/WebProductApp.tsx",
            "src/features/chat/ChatDemoPage.tsx",
            "src/features/avatar-lab/AvatarLabPage.tsx",
            "src/features/knowledge/KnowledgePage.tsx",
        ],
        "desktop": [
            "src/product/desktop/DesktopProductApp.tsx",
            "src/features/desktop-pet/DesktopPetPage.tsx",
            "src/features/desktop-settings/DesktopSettingsPage.tsx",
        ],
    }
    (tmp_path / "release").mkdir()
    (tmp_path / "release/products.json").write_text(json.dumps(release), encoding="utf-8")
    (output / "chatwaifu-product.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "product": product,
                "version": release["products"][product]["version"],
                "modules": required[product],
            }
        ),
        encoding="utf-8",
    )

    verify_product_artifact(product, tmp_path)


def test_artifact_verifier_rejects_cross_product_module(tmp_path: Path) -> None:
    release = json.loads((ROOT / "release/products.json").read_text(encoding="utf-8"))
    output = tmp_path / release["products"]["web"]["frontend_output"]
    output.mkdir(parents=True)
    (tmp_path / "release").mkdir()
    (tmp_path / "release/products.json").write_text(json.dumps(release), encoding="utf-8")
    (output / "chatwaifu-product.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "product": "web",
                "version": release["products"]["web"]["version"],
                "modules": [
                    "src/product/web/WebProductApp.tsx",
                    "src/features/chat/ChatDemoPage.tsx",
                    "src/features/avatar-lab/AvatarLabPage.tsx",
                    "src/features/knowledge/KnowledgePage.tsx",
                    "src/features/desktop-pet/DesktopPetPage.tsx",
                ],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="foreign modules"):
        verify_product_artifact("web", tmp_path)
