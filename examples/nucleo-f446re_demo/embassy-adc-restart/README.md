# Embassy STM32 ADC restart validation

This bundle tests whether a ring-buffered ADC can resume sampling in channel
order after a stop. Agentic Hardware-in-the-Loop (Agentic HIL) ran the same
test plans with the original and patched Embassy firmware on a NUCLEO-F446RE.

## What the change does

The [patch](patches/embassy-stm32-adc-restart.diff) saves the conversion mode
when creating the ring-buffered ADC. On restart after a stop, it re-enables
the ADC and reapplies that mode before starting conversions. On the DMA and
BDMA restart path, it also reloads the transfer count and resets the buffer
position so sampling resumes at the start of the ring.

## Coverage and limits

- The measurements cover one NUCLEO-F446RE board (`adc_v1`) at Embassy
  `c135b62af805273792354b9fe460b46582edc956`.
- The `stm32l476rg` (`adc_v3`) was compile-checked only using [`adc-check/`](adc-check/).
- The hardware comparison exercised the combined ADC and DMA changes. There
  was no standalone measurement of the DMA change.

## The two images

- `main-c135b62` uses the pinned Embassy revision with no patch.
- `fix-c135b62` uses the same revision with the ADC restart patch. Its `I`
  banner appends `+patch.a2fc728b9d2cff33` to the revision.

The images use the same test firmware. The archived ELF SHA-256 values,
dependency lock hashes, and source tree hashes are in
[`evidence/builds.json`](evidence/builds.json).

## The setup

OpenOCD drives the NUCLEO-F446RE through its on-board ST-LINK/V2-1.
The bench ran Agentic HIL serve 0.29.0. The ST-LINK virtual COM port carries
USART2 at 115200 baud. ADC1 samples just the two internal channels, IN17
(VREFINT) and IN18 (temperature sensor), in that order. The ADC needs no
external input wiring.

## The lines on USART2

`R`, `A`, and `X` are unframed. The other lines have the format
`HQ726 <type> seq=<n> img=<id> ... crc32=<hex>` and end with LF. The sequence
starts at zero and the CRC32 covers the bytes before the ` crc32=` field.
Binary payloads are base64 encoded, with ADC sample values packed as 12-bit
integers.

| Line | Meaning |
|---|---|
| `R` | Ready after reset. Identifies the running image. |
| `A` | Acknowledges `RUN <cell>`. |
| `I` | Image and run banner, including revision, lock and tree hashes, and test parameters. |
| `V` | Channel sample ranges, separation flag, and failed-read count. |
| `W` | Raw samples for the channel-separation check. |
| `Q` | Per-read control outcomes. |
| `F` | Selected full sample buffers, or `ABSENT` for an unused slot. |
| `T` | Per-attempt restart records. |
| `L` | Interrupt-load settings and observed interrupt count. |
| `C` | Control outcome counts and diagnostics. |
| `S` | Restart outcome counts, cycle latencies, and diagnostics. |
| `E` | End of capture. Counts the preceding bytes starting at `I`. |
| `X` | Refusal, with a reason such as an unknown command. |

The host sends `NEXT` after each raw record line to advance to the next line
or to the final verdict.

## What the records were expected to show

`V` and `W` establish that the internal channels have separate sample ranges.
The control block keeps the ADC running between attempts, with recovery
after an error. The restart block runs a start/read/stop cycle for each
attempt. Working restarts should return samples in the same IN17, IN18 order
as the control reads. To pass step 8, the control (`C`) and restart (`S`)
summaries must each report 1,000 attempts, zero shifted, zero mixed, and zero
unclassified reads, and at most ten errors. The restart diagnostics
distinguish channel-order failures from cases where the ADC stays off after
start.

## Results

The evaluator checked 14 archived captures, seven per image. All six group
plans recorded 1,000 successful control reads per image. With `main-c135b62`,
all 1,000 restart attempts per group found ADON clear and returned no samples.
With `fix-c135b62`, all 1,000 restart reads per group succeeded without shifted
or mixed samples. Latencies in the evaluator table are in CPU cycles.

| image | cell | control ok | control error | restart ok | restart error | shifted and mixed | x_adon_off | lat_p50 | lat_max | variant verdict |
|---|---|---|---|---|---|---|---|---|---|---|
| main-c135b62 | V | - | - | - | - | - | 0 | - | - | restart_inoperative |
| main-c135b62 | G-R4-L0 | 1000 | 0 | 0 | 1000 | 0 | 1000 | 1048560 | 1048560 | restart_inoperative |
| main-c135b62 | G-R4-L1 | 1000 | 0 | 0 | 1000 | 0 | 1000 | 1048560 | 1048560 | restart_inoperative |
| main-c135b62 | G-R16-L0 | 1000 | 0 | 0 | 1000 | 0 | 1000 | 1048560 | 1048560 | restart_inoperative |
| main-c135b62 | G-R16-L1 | 1000 | 0 | 0 | 1000 | 0 | 1000 | 1048560 | 1048560 | restart_inoperative |
| main-c135b62 | G-R64-L0 | 1000 | 0 | 0 | 1000 | 0 | 1000 | 1048560 | 1048560 | restart_inoperative |
| main-c135b62 | G-R64-L1 | 1000 | 0 | 0 | 1000 | 0 | 1000 | 1048560 | 1048560 | restart_inoperative |
| fix-c135b62 | V | - | - | - | - | - | 0 | - | - | not_reproduced |
| fix-c135b62 | G-R4-L0 | 1000 | 0 | 1000 | 0 | 0 | 0 | 18128 | 18224 | not_reproduced |
| fix-c135b62 | G-R4-L1 | 1000 | 0 | 1000 | 0 | 0 | 0 | 18176 | 21248 | not_reproduced |
| fix-c135b62 | G-R16-L0 | 1000 | 0 | 1000 | 0 | 0 | 0 | 65360 | 65472 | not_reproduced |
| fix-c135b62 | G-R16-L1 | 1000 | 0 | 1000 | 0 | 0 | 0 | 65904 | 69600 | not_reproduced |
| fix-c135b62 | G-R64-L0 | 1000 | 0 | 1000 | 0 | 0 | 0 | 254288 | 254384 | not_reproduced |
| fix-c135b62 | G-R64-L1 | 1000 | 0 | 1000 | 0 | 0 | 0 | 254384 | 256512 | not_reproduced |

### Reproducing the table

Run `python3 validation/hq-726/evaluate.py` from the workspace root for the
full JSON report. The following command prints the table from the same
archived captures.

```bash
PYTHONPATH=validation/hq-726 python3 - <<'PY'
from evaluate import results_table, verify_campaign

print(results_table(verify_campaign("validation/hq-726")), end="")
PY
```

## The test plans

[`plans/V.yaml`](plans/V.yaml) checks channel separation with 256 samples per
channel. The six group plans in [`plans/`](plans/) use read lengths of 4, 16,
and 64 samples, each with the test interrupt load off (`L0`) and on (`L1`).
Each group runs 1,000 control attempts and 1,000 restart attempts.

- Steps 1–4 flash the image, open the console, reset the board, and read the ready line.
- Step 5 sends `RUN <cell>`. Step 6 reads `A` and the raw records, sending
  `NEXT` between records. It ends with a read. Step 7 sends the final `NEXT`.
  Step 8 reads `E` for `V` and `C`, `S`, and `E` for the group cells.
  Step 9 closes the console on success. If step 8 fails, cleanup closes it.

## Running the plans

Build one variant using the recipe below. In the Agentic HIL workspace,
configure the OpenOCD debugger as `f446re` and the ST-LINK virtual COM port
as `f446re_vcp`. From the workspace root, where the bundle is at
`validation/hq-726`, run a plan using `test-reactor`.

```bash
agentic-hil test-reactor --test-config validation/hq-726/plans/V.yaml --wait-s 60 --json
```

Run all seven plans on each image. Both builds write the same ELF path, so
check the image in the `I` banner and save the reports by image and plan. If
the bundle lives elsewhere, adjust the plan's `image_path` and the command's
plan path. Expect `comparator_unmet` at step 8 on the unmodified group runs
because their restart counts fail the comparator.

## Building the images

From a fresh project clone, enter the bundle. The build uses Bash, Git, and
`sha256sum`.

```bash
cd validation/hq-726
```

Select Rust 1.100.1 with the `thumbv7em-none-eabihf` target. For offline
setup with the target already installed, set `HQ736_CARGO` and `HQ736_RUSTC`
to the installed 1.100.1 binaries and skip the Rustup commands.

```bash
rustup toolchain install 1.100.1
rustup target add --toolchain 1.100.1 thumbv7em-none-eabihf
export HQ736_CARGO="$(rustup which --toolchain 1.100.1 cargo)"
export HQ736_RUSTC="$(rustup which --toolchain 1.100.1 rustc)"
```

For offline checkout, set `HQ736_EMBASSY_SOURCE` to a local Embassy
repository containing the pinned revision before running these commands.

```bash
embassy_source=${HQ736_EMBASSY_SOURCE:-https://github.com/embassy-rs/embassy}
mkdir -p variants/fix
git clone --no-checkout -c core.symlinks=false -- "$embassy_source" variants/fix/embassy
git -C variants/fix/embassy checkout --detach c135b62af805273792354b9fe460b46582edc956
git -C variants/fix/embassy apply < patches/embassy-stm32-adc-restart.diff
git -C variants/fix/embassy apply --reverse --check < patches/embassy-stm32-adc-restart.diff
```

The offline builds need Cargo's cache populated for both checked-in lockfiles.
Skip these fetch commands if the cache already contains the dependencies. With
network access, run them once to populate it. The temporary crate uses the main
overlay for the second fetch.

```bash
RUSTC="$HQ736_RUSTC" "$HQ736_CARGO" fetch --locked --target thumbv7em-none-eabihf --manifest-path firmware/Cargo.toml
(
    fetch_dir=$(mktemp -d)
    trap 'rm -r -- "$fetch_dir"' EXIT
    cp -R firmware/src firmware/build.rs "$fetch_dir/"
    cp variants/main-c135b62/Cargo.toml variants/main-c135b62/Cargo.lock "$fetch_dir/"
    cp variants/main-c135b62/src/rev.rs "$fetch_dir/src/rev.rs"
    RUSTC="$HQ736_RUSTC" "$HQ736_CARGO" fetch --locked --target thumbv7em-none-eabihf --manifest-path "$fetch_dir/Cargo.toml"
)
```

Build the fix with the `[patch]` table in `firmware/Cargo.toml`. When
`HQ736_EMBASSY_SOURCE` is set, the helper prepares a fresh patched checkout from
that local mirror and preserves any pre-existing checkout.

```bash
bash ./rebuild-images.sh --offline --release --variant fix
```

Build main with `Cargo.toml`, `Cargo.lock`, and `src/rev.rs` temporarily copied
from `variants/main-c135b62/` into `firmware/`. The helper restores
`firmware/Cargo.toml`, `firmware/Cargo.lock`, and `firmware/src/rev.rs` on
success or failure.

```bash
bash ./rebuild-images.sh --offline --release --variant main
```

Both builds write `firmware/target/thumbv7em-none-eabihf/release/hq726-fw`. The
helper prints the ELF hash comparison before the next build overwrites the file.

The rebuilds reported these exact lines from `rustc -V` and `cargo -V`.

```text
rustc 1.100.1 (20ddd0171 2026-11-25)
cargo 1.100.1 (3acc79c0c 2026-11-05)
```

The offline verification started in a fresh project clone with neither
`variants/fix/embassy` nor `firmware/target` present. The patch applied and
passed the reverse check. Both images built, and the main build restored all
three fix files byte for byte. The NUCLEO-F446RE ran these exact ELFs and
returned UART banners that matched the revision, lock SHA-256, and tree
SHA-256 in [`evidence/builds.json`](evidence/builds.json). The
[command transcript and bench receipts](evidence/rebuild-verification.txt)
record the build and flash hashes and both captured banners.

| Image | Archived ELF SHA-256 | Rebuilt ELF SHA-256 | Result |
|---|---|---|---|
| fix-c135b62 | 1de1efb3ea23a29cd8688472cd127ae63ac45b6382f1130e03ef6d5b7a0915f3 | 08a554b06e0708d7dad7102afefa02a1c7aa57b6dc88b0586f52ee675a88f5e8 | mismatch |
| main-c135b62 | 053f07dc92f80134ab566df3ad2ca155d6fa6d34e6bad3553d1627b281a186cf | 053f07dc92f80134ab566df3ad2ca155d6fa6d34e6bad3553d1627b281a186cf | match |

Both release profiles use `debug = 1` and `strip = "debuginfo"`. Build paths
can affect the ELF bytes, so compare the observed hashes for each rebuild.
The patch SHA-256 is `a2fc728b9d2cff33670f5ec0f5c93f2de88e878e37c84ea5a0395fab4cec6bd3`.
The `adc-check` crate compile-checks the patch for `stm32l476rg`.

## Where things are

| Path | Contents |
|---|---|
| [`firmware/`](firmware/) | F446 test firmware and default patched build. |
| [`variants/main-c135b62/`](variants/main-c135b62/) | Build overlay for the unmodified image. |
| [`adc-check/`](adc-check/) | Compile check for `stm32l476rg`. |
| [`patches/`](patches/) | Patch against the pinned Embassy sources. |
| [`plans/`](plans/) | Seven Agentic HIL test plans. |
| [`evidence/runs/`](evidence/runs/) | `report.json` and `console.txt` for each image and plan. |
| [`evidence/builds.json`](evidence/builds.json) | Archived image identities and digests. |
| [`evidence/rebuild-verification.txt`](evidence/rebuild-verification.txt) | Rebuild transcript, ELF comparisons, and captured banners. |
| [`evaluate.py`](evaluate.py) | Offline evaluator for the archived campaign. |
| [`rebuild-images.sh`](rebuild-images.sh) | Build helper for both images. |

### Report redactions

The redaction specification covers these fields in `evidence/runs/*/*/report.json`.

| Report field | Detail |
|---|---|
| `log_path`, `report_path`, `canonical_report_path`, `test_config_path` | Local paths. |
| `config_in_force` | `path` and digest fields `digest`, `digest_algorithm`, and `file_digest`. |
| `identity` | Device fields `device` and `stable_device`, and serial fields `expected_serial_number` and `found_serial_number`. |
| `user`, `submitted_by`, `submitted_by_source`, `lease_id` | User, submitter, and lease metadata. |
| `resources` | Probe serial, for example `probe:<probe-serial>` and `com:serial:<probe-serial>`. |

The archived reports use `<redacted>` for field values, `<path>` for paths
embedded in report text, and `<probe-serial>` for probe serial numbers. The
redaction specification also lists `<bench-host>`. The archived reports omit
`user` and contain no `<bench-host>` marker.

## How this was made

AI assisted with the patch and preparation of this evidence bundle. The
[Agentic HIL project](https://github.com/agentic-hil/agentic-hil) provides the
tooling used to flash and reset the board and capture USART2 records. The
evaluator checked the archived captures. Human review of this README has yet
to be recorded.

## Licensing

The firmware, plans, evaluator, evidence, and README are licensed under
Apache-2.0. [Agentic HIL repository license](https://github.com/agentic-hil/agentic-hil/blob/6ec21977651a21507e01df3e0736707f5a264f80/LICENSE)

The ADC restart patch is a change to Embassy and is offered under MIT OR
Apache-2.0.
[Embassy license terms at the pinned revision](https://github.com/embassy-rs/embassy/blob/c135b62af805273792354b9fe460b46582edc956/README.md#license)

The Embassy checkout and Rust crates are fetched separately under their own
license terms.
