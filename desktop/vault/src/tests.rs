use super::*;
use std::cell::RefCell;

const DIGEST: &[u8; 64] = b"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

#[derive(Default)]
struct Fake(RefCell<Option<Secret>>);
impl Store for Fake {
    fn read(&self, account: &str) -> Result<Secret> {
        assert_eq!(account.as_bytes(), DIGEST);
        Ok(self.0.borrow().clone().unwrap_or_default())
    }

    fn write(&self, account: &str, bytes: &[u8]) -> Result<()> {
        assert_eq!(account.as_bytes(), DIGEST);
        self.0.replace(Some(Zeroizing::new(bytes.to_vec())));
        Ok(())
    }

    fn remove(&self, account: &str) -> Result<()> {
        assert_eq!(account.as_bytes(), DIGEST);
        self.0.replace(None);
        Ok(())
    }
}

#[test]
fn same_scoped_account_handles_replacement_and_missing_items() {
    assert_eq!(SERVICE, "DANDORI.connections.v1");
    let store = Fake::default();
    let mut output = [17; MAX];
    assert_eq!(request(&store, READ, DIGEST, &mut output), 0);
    assert_eq!(output, [0; MAX]);
    for value in [&[b'x'; MAX][..], "再認証".as_bytes()] {
        assert_eq!(request(&store, WRITE, DIGEST, &mut value.to_vec()), 0);
        assert_eq!(
            request(&store, READ, DIGEST, &mut output),
            value.len() as i32
        );
        assert_eq!(&output[..value.len()], value);
        assert!(output[value.len()..].iter().all(|c| *c == 0));
    }
    for _ in 0..2 {
        assert_eq!(request(&store, REMOVE, DIGEST, &mut []), 0);
    }
    assert_eq!(request(&store, READ, DIGEST, &mut output), 0);
}

#[test]
fn invalid_abi_requests_stop_before_os_access() {
    use std::ptr::{null, null_mut};
    assert_eq!(dandori_vault_abi(), 1);
    let mut buf = [0u8; MAX];
    // These inputs are malformed even for valid accounts. No call can reach a real store.
    unsafe {
        assert_eq!(
            dandori_vault_request(READ, null(), 64, buf.as_mut_ptr(), MAX),
            INVALID
        );
        assert_eq!(
            dandori_vault_request(READ, DIGEST.as_ptr(), 64, null_mut(), MAX),
            INVALID
        );
        assert_eq!(
            dandori_vault_request(READ, DIGEST.as_ptr(), 64, buf.as_mut_ptr(), MAX - 1),
            INVALID
        );
        assert_eq!(
            dandori_vault_request(REMOVE, DIGEST.as_ptr(), 64, buf.as_mut_ptr(), MAX),
            INVALID
        );
        assert_eq!(
            dandori_vault_request(999, DIGEST.as_ptr(), 64, null_mut(), 0),
            INVALID
        );
    }
}

#[test]
fn reject_malformed_identity_and_chunk_without_mutation() {
    let store = Fake::default();
    for invalid in [&DIGEST[..63], &[b'G'; 64][..], &[0; 64][..]] {
        assert_eq!(request(&store, WRITE, invalid, &mut [120]), INVALID);
    }
    assert_eq!(request(&store, WRITE, DIGEST, &mut [0xff]), INVALID);
    assert_eq!(request(&store, WRITE, DIGEST, &mut []), INVALID);
    assert_eq!(
        request(&store, WRITE, DIGEST, &mut [b'x'; MAX + 1]),
        INVALID
    );
    assert!(store.0.borrow().is_none());
}

#[test]
fn oversized_vault_reply_is_an_error_and_never_a_partial_read() {
    let store = Fake::default();
    store.0.replace(Some(Zeroizing::new(vec![b'a'; MAX + 1])));
    let mut out = [b'x'; MAX];
    assert_eq!(request(&store, READ, DIGEST, &mut out), UNAVAILABLE);
    assert_eq!(out, [0; MAX]);
}
