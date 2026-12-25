# DANDORI credential bridge

The Rust library runs in the engine process. It calls Keychain on macOS or
Credential Manager on Windows. It has no command line, listener or credential
file. The only operations are read, replace and remove. The service namespace
is fixed to `DANDORI.connections.v1`. The host passes the same 64-byte lowercase
account digest that the existing connector uses. Account identifiers, workspace
paths and provider URLs stay out of the platform target name.

The caller owns one transfer buffer. Reads return at most 2,560 bytes. The
connector already chunks larger grants and writes the pointer last. The bridge
wipes the transfer buffer after every operation and zeroes temporary Rust
copies when dropped. The caller still holds the returned credential in memory.
An absent key yields an empty result. A locked vault, denied access or mismatched
library fails the request without fallback.

A frozen Mac service loads its signed library from the engine bundle's Frameworks
directory. On Windows the DLL sits next to the engine executable. A managed
checkout verifies and pins the signed library with the worker before the next
start. Source-only installations use the original platform adapter for backward
compatibility. No credential migration or export is necessary.

From the repository root, run the offline checks with

```sh
cargo test --locked --manifest-path desktop/vault/Cargo.toml --target-dir desktop/target
cargo build --locked --release --manifest-path desktop/vault/Cargo.toml --target-dir desktop/target
python desktop/verify_vault.py desktop/target/release
```

The optional cross-binding round trip uses a unique disposable account. It is
enabled only on a disposable CI runner with `CI=true` and
`DANDORI_CI_CREDENTIAL_TEST=1`. The ordinary tests never read or write the OS store.
