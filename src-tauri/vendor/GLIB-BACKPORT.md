# glib 0.18.5 compatibility backport

Upstream package: glib 0.18.5 from crates.io,
SHA-256 233daaf6e83ae6a12a52055f568f9d7cf4671dabb78ff9560ab6da230ce00ee5
(matched the previous application Cargo.lock). The complete distributed
crate is retained, including its MIT LICENSE, COPYRIGHT and upstream VCS
metadata. The only code changes are the two pointer-mutability lines in
src/variant_iter.rs, implementing gtk-rs/gtk-rs-core PR #1343
(https://github.com/gtk-rs/gtk-rs-core/pull/1343), addressing
https://rustsec.org/advisories/RUSTSEC-2024-0429.html.

Tauri's GTK-rs 0.18 requirement prevents a direct 0.20 update. The crate
version remains 0.18.5; do not change the version to conceal advisory results.
CI must demonstrate that the application lockfile and Linux dependency tree
select this exact local source and that the optimized iterator test passes:
cargo run --locked --release --manifest-path tests/qa_glib/Cargo.toml.
The Linux desktop builds still require full package/interactive qualification.
Remove the backport when the upstream GTK-rs migration is available.
