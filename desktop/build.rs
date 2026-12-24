#[cfg(feature = "desktop")]
fn build_themes() {
    use std::{fs, path::Path};
    let source = Path::new("../core/static");
    let mut css = String::new();
    for name in [
        "workspace-themes",
        "ukiyoe",
        "sakura",
        "kraken",
        "christmas",
    ] {
        let path = source.join(format!("{name}.css"));
        println!("cargo:rerun-if-changed={}", path.display());
        let raw = fs::read_to_string(path).expect("Missing theme");
        if name == "workspace-themes" {
            css.push_str(&raw);
        } else {
            let vars = raw
                .split_once(":root{")
                .and_then(|(_, v)| v.split_once('}'))
                .expect("Image variables")
                .0;
            assert!(vars.contains("data:image/") && !vars.contains("url(\"https:"));
            css.push_str(&format!(":root{{{vars}}}\n"));
        }
    }
    let target = "ui/themes.css";
    if fs::read_to_string(target).ok().as_ref() != Some(&css) {
        fs::write(target, css).expect("Cannot stage the offline themes");
    }
}

fn main() {
    #[cfg(feature = "desktop")]
    {
        build_themes();
        if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos") {
            use std::{env, path::PathBuf, process::Command};
            println!("cargo:rerun-if-changed=src/updates.m");
            let obj = PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("updates.o");
            let arch = if env::var("CARGO_CFG_TARGET_ARCH").unwrap() == "aarch64" {
                "arm64"
            } else {
                "x86_64"
            };
            assert!(Command::new("/usr/bin/clang")
                .args([
                    "-arch",
                    arch,
                    "-fobjc-arc",
                    "-Wall",
                    "-Werror",
                    "-c",
                    "src/updates.m",
                    "-o"
                ])
                .arg(&obj)
                .status()
                .unwrap()
                .success());
            println!("cargo:rustc-link-arg={}", obj.display());
            println!("cargo:rustc-link-lib=framework=AppKit");
        }
        tauri_build::build()
    }
}
