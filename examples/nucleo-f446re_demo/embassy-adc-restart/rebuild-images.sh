#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 4 || $1 != --offline || $2 != --release || $3 != --variant ]]; then
    printf 'Usage: %s --offline --release --variant {fix|main}\n' "${0##*/}" >&2
    exit 2
fi

variant=$4
# Archived ELF digests from evidence/builds.json.
case $variant in
    fix) archived_sha=1de1efb3ea23a29cd8688472cd127ae63ac45b6382f1130e03ef6d5b7a0915f3 ;;
    main) archived_sha=053f07dc92f80134ab566df3ad2ca155d6fa6d34e6bad3553d1627b281a186cf ;;
    *) printf 'Unknown image variant: %s\n' "$variant" >&2; exit 2 ;;
esac

bundle=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
firmware=$bundle/firmware
embassy=$bundle/variants/fix/embassy
patch=$bundle/patches/embassy-stm32-adc-restart.diff
revision=c135b62af805273792354b9fe460b46582edc956
target=thumbv7em-none-eabihf
image=$firmware/target/$target/release/hq726-fw
cargo=${HQ736_CARGO:-cargo}
rustc=${HQ736_RUSTC:-rustc}
source_repo=${HQ736_EMBASSY_SOURCE:-}
overlay_files=(Cargo.toml Cargo.lock src/rev.rs)

# The shared ELF and the temporary source overlay both require exclusive use.
scratch=$firmware/target/.hq736-rebuild
mkdir -p -- "$firmware/target"
if ! mkdir -- "$scratch"; then
    printf 'Rebuild workspace is already in use: %s\n' "$scratch" >&2
    exit 1
fi

restore_overlay=false
cleanup() {
    local status=$? restore_failed=false path
    trap '' INT TERM
    if "$restore_overlay"; then
        for path in "${overlay_files[@]}"; do
            cp -- "$scratch/fix/$path" "$firmware/$path" || restore_failed=true
        done
    fi
    if [[ -e "$scratch/original-embassy" || -L "$scratch/original-embassy" ]]; then
        if [[ -e "$embassy" || -L "$embassy" ]]; then
            mv -- "$embassy" "$scratch/rebuilt-embassy" || restore_failed=true
        fi
        if ! "$restore_failed"; then
            mv -- "$scratch/original-embassy" "$embassy" || restore_failed=true
        fi
    fi
    if "$restore_failed"; then
        printf 'Could not restore the build inputs. Backups are in %s\n' "$scratch" >&2
        exit 1
    fi
    rm -r -- "$scratch" < /dev/null
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ $variant == fix ]]; then
    if [[ -n $source_repo ]]; then
        if [[ ! -d $source_repo ]]; then
            printf 'HQ736_EMBASSY_SOURCE must name a local Git repository.\n' >&2
            exit 1
        fi
        git clone --no-checkout -c core.symlinks=false -- "$source_repo" "$scratch/new-embassy"
        git -C "$scratch/new-embassy" checkout --detach "$revision"
        git -C "$scratch/new-embassy" apply < "$patch"
        mkdir -p -- "$bundle/variants/fix"
        if [[ -e "$embassy" || -L "$embassy" ]]; then
            mv -- "$embassy" "$scratch/original-embassy"
        fi
        mv -- "$scratch/new-embassy" "$embassy"
    fi
    if [[ ! -e "$embassy/.git" ]] || [[ $(git -C "$embassy" rev-parse HEAD) != "$revision" ]]; then
        printf 'Prepare the patched checkout at variants/fix/embassy or set HQ736_EMBASSY_SOURCE.\n' >&2
        exit 1
    fi
    git -C "$embassy" apply --reverse --check < "$patch"
else
    mkdir -p -- "$scratch/fix/src"
    for path in "${overlay_files[@]}"; do
        cp -p -- "$firmware/$path" "$scratch/fix/$path"
    done
    restore_overlay=true
    for path in "${overlay_files[@]}"; do
        cp -- "$bundle/variants/main-c135b62/$path" "$firmware/$path"
    done
fi

# Cargo reuses the build script's output across overlays unless an input is newer.
touch -- "$firmware/Cargo.lock"
"$rustc" -V
"$cargo" -V
(
    cd -- "$bundle/../.."
    CARGO_NET_OFFLINE=true CARGO_TARGET_DIR="$firmware/target" RUSTC="$rustc" \
        "$cargo" build --offline --release \
        --manifest-path validation/hq-726/firmware/Cargo.toml \
        --target "$target" \
        --config validation/hq-726/firmware/.cargo/config.toml \
        --config "build.rustc=\"$rustc\""
)

rebuilt_sha=$(sha256sum < "$image")
rebuilt_sha=${rebuilt_sha%% *}
result=mismatch
if [[ $rebuilt_sha == "$archived_sha" ]]; then
    result=match
fi
printf '%s-c135b62 rebuilt SHA-256 %s archived SHA-256 %s result %s\n' \
    "$variant" "$rebuilt_sha" "$archived_sha" "$result"
