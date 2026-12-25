fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos") {
        // Keep the temporary Cargo build directory out of the installed identity.
        println!("cargo:rustc-cdylib-link-arg=-Wl,-install_name,@rpath/libdandori_vault.dylib");
    }
}
