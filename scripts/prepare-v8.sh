#!/usr/bin/env bash
# Run only in the native-sdk build stage, from the pinned codex-rs directory.
set -euo pipefail
target=$(rustc -vV | awk '/^host: / {print $2}')
version=152.2.0
revision=90a65f887a0c0f048f3784afbcb320b373c8a2e0
repo=https://github.com/openai-oss-forks/rusty_v8.git
grep -Fxq "source = \"git+$repo?rev=$revision#$revision\"" Cargo.lock
grep -Fxq "v8 = { git = \"$repo\", rev = \"$revision\" }" Cargo.toml
git init -q /build/rusty_v8
git -C /build/rusty_v8 fetch --depth 1 "$repo" "$revision"
git -C /build/rusty_v8 checkout --quiet --detach "$revision"
sed -i '/^v8 = { git = /c\v8 = { path = "/build/rusty_v8" }' Cargo.toml
sed -i '/^source = "git+https:\/\/github.com\/openai-oss-forks\/rusty_v8\.git?/d' Cargo.lock
checksums="$PWD/../third_party/v8/rusty_v8_${version//./_}.sha256"
mkdir -p /build/v8
cd /build/v8
archive="librusty_v8_ptrcomp_sandbox_release_${target}.a.gz"
binding="src_binding_ptrcomp_sandbox_release_${target}.rs"
for file in "$archive" "$binding"; do
    curl -fsSL --retry 3 "https://github.com/openai/codex/releases/download/rusty-v8-v$version/$file" -o "$file"
    grep -F "  $file" "$checksums" | sha256sum --check -
done
mv "$archive" lib.a.gz
mv "$binding" binding.rs
