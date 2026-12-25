//! An in-process bridge to one OS credential namespace. Never accept a
//! service name, target path, account selector or executable from a web view.
#![deny(unsafe_op_in_unsafe_fn)]

use zeroize::Zeroizing;

const SERVICE: &str = "DANDORI.connections.v1";
// The host splits larger grants into chunks and commits an atomic pointer.
// The limit deliberately matches Windows Credential Manager on both platforms.
const MAX: usize = 2560;
const READ: u32 = 1;
const WRITE: u32 = 2;
const REMOVE: u32 = 3;
const INVALID: i32 = -1;
const UNAVAILABLE: i32 = -2;
type Secret = Zeroizing<Vec<u8>>;
type Result<T> = std::result::Result<T, ()>;

trait Store {
    fn read(&self, account: &str) -> Result<Secret>;
    fn write(&self, account: &str, bytes: &[u8]) -> Result<()>;
    fn remove(&self, account: &str) -> Result<()>;
}

struct System;

#[cfg(target_os = "macos")]
impl Store for System {
    fn read(&self, account: &str) -> Result<Secret> {
        match security_framework::passwords::get_generic_password(SERVICE, account) {
            Ok(bytes) => Ok(Zeroizing::new(bytes)),
            Err(e) if e.code() == security_framework_sys::base::errSecItemNotFound => {
                Ok(Secret::default())
            }
            Err(_) => Err(()),
        }
    }

    fn write(&self, account: &str, bytes: &[u8]) -> Result<()> {
        // The framework handles an existing entry via SecItemUpdate.
        security_framework::passwords::set_generic_password(SERVICE, account, bytes).map_err(|_| ())
    }

    fn remove(&self, account: &str) -> Result<()> {
        match security_framework::passwords::delete_generic_password(SERVICE, account) {
            Ok(()) => Ok(()),
            Err(e) if e.code() == security_framework_sys::base::errSecItemNotFound => Ok(()),
            Err(_) => Err(()),
        }
    }
}

#[cfg(windows)]
mod windows {
    use super::*;
    use std::{ptr, slice};
    use windows_sys::Win32::{
        Foundation::{GetLastError, ERROR_NOT_FOUND},
        Security::Credentials::{
            CredDeleteW, CredFree, CredReadW, CredWriteW, CREDENTIALW,
            CRED_MAX_CREDENTIAL_BLOB_SIZE, CRED_PERSIST_LOCAL_MACHINE, CRED_TYPE_GENERIC,
        },
    };
    use zeroize::Zeroize;
    const _: () = assert!(MAX == CRED_MAX_CREDENTIAL_BLOB_SIZE as usize);

    fn target(account: &str) -> Vec<u16> {
        format!("{SERVICE}/{account}")
            .encode_utf16()
            .chain([0])
            .collect()
    }

    // CredReadW owns a single allocation containing the blob. Free once on all exits.
    struct Entry(*mut CREDENTIALW);
    impl Drop for Entry {
        fn drop(&mut self) {
            unsafe { CredFree(self.0.cast()) }
        }
    }

    impl Store for System {
        fn read(&self, account: &str) -> Result<Secret> {
            let name = target(account);
            let mut ptr = ptr::null_mut();
            // SAFETY: name is terminated and the output variable is writable.
            if unsafe { CredReadW(name.as_ptr(), CRED_TYPE_GENERIC, 0, &mut ptr) } == 0 {
                return if unsafe { GetLastError() } == ERROR_NOT_FOUND {
                    Ok(Secret::default())
                } else {
                    Err(())
                };
            }
            if ptr.is_null() {
                return Err(());
            }
            let allocation = Entry(ptr);
            // SAFETY: CredReadW succeeded. The OS allocation lives to the end of this scope.
            let entry = unsafe { &*allocation.0 };
            let n = entry.CredentialBlobSize as usize;
            if n == 0 || n > MAX || entry.CredentialBlob.is_null() {
                return Err(());
            }
            let bytes = unsafe { slice::from_raw_parts_mut(entry.CredentialBlob, n) };
            let owned = Zeroizing::new(bytes.to_vec());
            bytes.zeroize();
            Ok(owned)
        }

        fn write(&self, account: &str, bytes: &[u8]) -> Result<()> {
            let mut name = target(account);
            let mut user: Vec<_> = "DANDORI".encode_utf16().chain([0]).collect();
            let mut value = Zeroizing::new(bytes.to_vec());
            let entry = CREDENTIALW {
                Type: CRED_TYPE_GENERIC,
                TargetName: name.as_mut_ptr(),
                UserName: user.as_mut_ptr(),
                CredentialBlob: value.as_mut_ptr(),
                CredentialBlobSize: bytes.len() as u32,
                Persist: CRED_PERSIST_LOCAL_MACHINE,
                ..Default::default()
            };
            // SAFETY: all referenced buffers are live, sized and owned by this call.
            if unsafe { CredWriteW(&entry, 0) } == 0 {
                Err(())
            } else {
                Ok(())
            }
        }

        fn remove(&self, account: &str) -> Result<()> {
            let name = target(account);
            if unsafe { CredDeleteW(name.as_ptr(), CRED_TYPE_GENERIC, 0) } != 0
                || unsafe { GetLastError() } == ERROR_NOT_FOUND
            {
                Ok(())
            } else {
                Err(())
            }
        }
    }
}

#[cfg(not(any(target_os = "macos", windows)))]
compile_error!("DANDORI credentials require macOS Keychain or Windows Credential Manager");

fn request(store: &impl Store, op: u32, account: &[u8], data: &mut [u8]) -> i32 {
    if account.len() != 64
        || !account
            .iter()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(c))
    {
        return INVALID;
    }
    let Ok(account) = std::str::from_utf8(account) else {
        return INVALID;
    };
    match op {
        READ if data.len() == MAX => {
            data.fill(0);
            match store.read(account) {
                Ok(value) if value.len() <= MAX => {
                    data[..value.len()].copy_from_slice(&value);
                    value.len() as i32
                }
                _ => UNAVAILABLE,
            }
        }
        WRITE if !data.is_empty() && data.len() <= MAX && std::str::from_utf8(data).is_ok() => {
            store.write(account, data).map_or(UNAVAILABLE, |_| 0)
        }
        REMOVE if data.is_empty() => store.remove(account).map_or(UNAVAILABLE, |_| 0),
        _ => INVALID,
    }
}

#[no_mangle]
pub extern "C" fn dandori_vault_abi() -> u32 {
    1
}

/// Returns the number of bytes read, zero for successful mutations or a
/// missing record, and a negative status for failures. No error text crosses
/// the boundary. The caller owns and wipes the transfer buffer.
///
/// # Safety
/// `account` must reference 64 readable ASCII bytes. `data` must point to
/// `length` writable bytes disjoint from the account, or be null for deletion.
/// The caller keeps both buffers live for the duration of the call.
#[no_mangle]
pub unsafe extern "C" fn dandori_vault_request(
    op: u32,
    account: *const u8,
    account_len: usize,
    data: *mut u8,
    length: usize,
) -> i32 {
    if account.is_null() || account_len != 64 || length > MAX || (data.is_null() != (length == 0)) {
        return INVALID;
    }
    std::panic::catch_unwind(|| {
        // SAFETY: the caller guarantees both extents. No references escape.
        let account = unsafe { std::slice::from_raw_parts(account, account_len) };
        let data = if length == 0 {
            &mut []
        } else {
            unsafe { std::slice::from_raw_parts_mut(data, length) }
        };
        request(&System, op, account, data)
    })
    .unwrap_or(UNAVAILABLE)
}

#[cfg(test)]
mod tests;
