import base64
import json
import secrets

import pytest
from cryptography.exceptions import InvalidTag
from bot.services.passenger_crypto import ProfileCrypto


def _profile():
    return {"passenger": {"first_name": "SENTINEL_PRIVATE", "document": {"number": "SENTINEL_DOC"}},
            "customer": {"email": "private@example.invalid"}, "consent": {"storage": True}}


def test_each_profile_has_distinct_dek_and_every_field_is_encrypted():
    crypto = ProfileCrypto(secrets.token_bytes(32))
    first = crypto.encrypt(_profile(), owner_id=42)
    second = crypto.encrypt(_profile(), owner_id=42)
    a, b = crypto.metadata(first), crypto.metadata(second)
    assert a["profile_id"] != b["profile_id"]
    assert a["wrapped_dek"] != b["wrapped_dek"]
    assert set(a["fields"]) == {"passenger.first_name", "passenger.document.number", "customer.email", "consent.storage"}
    assert b"SENTINEL" not in first and b"private@example" not in first
    assert crypto.decrypt(first, owner_id=42) == _profile()
    with pytest.raises(InvalidTag):
        crypto.decrypt(first, owner_id=43)


def test_aad_rejects_profile_field_schema_and_ciphertext_mutations():
    crypto = ProfileCrypto(secrets.token_bytes(32))
    original = crypto.encrypt(_profile(), owner_id=42)
    data = crypto.metadata(original)
    fields = data["fields"]
    fields["passenger.first_name"], fields["passenger.document.number"] = (
        fields["passenger.document.number"], fields["passenger.first_name"])
    with pytest.raises(InvalidTag):
        crypto.decrypt(b"PP3" + json.dumps(data).encode(), owner_id=42)
    data = crypto.metadata(original)
    del data["fields"]["customer.email"]
    with pytest.raises(InvalidTag):
        crypto.decrypt(b"PP3" + json.dumps(data).encode(), owner_id=42)
    for key, replacement in (("profile_id", secrets.token_hex(16)), ("schema", 4)):
        data = crypto.metadata(original)
        data[key] = replacement
        with pytest.raises((InvalidTag, ValueError)):
            crypto.decrypt(b"PP3" + json.dumps(data).encode(), owner_id=42)
    data = crypto.metadata(original)
    raw = bytearray(base64.urlsafe_b64decode(data["fields"]["customer.email"]))
    raw[-1] ^= 1
    data["fields"]["customer.email"] = base64.urlsafe_b64encode(raw).decode()
    with pytest.raises(InvalidTag):
        crypto.decrypt(b"PP3" + json.dumps(data).encode(), owner_id=42)


def test_rotation_reads_old_writes_new_and_keeps_fields_and_identity():
    old_key, new_key = secrets.token_bytes(32), secrets.token_bytes(32)
    old = ProfileCrypto(old_key, kek_id="old")
    envelope = old.encrypt(_profile(), owner_id=42)
    rotating = ProfileCrypto(new_key, kek_id="new", old_keys={"old": old_key})
    assert rotating.decrypt(envelope, owner_id=42) == _profile()
    rotated = rotating.rewrap(envelope, owner_id=42)
    before, after = old.metadata(envelope), rotating.metadata(rotated)
    assert before["fields"] == after["fields"]
    assert before["profile_id"] == after["profile_id"]
    assert after["kek_id"] == "new"
    assert ProfileCrypto(new_key, kek_id="new").decrypt(rotated, owner_id=42) == _profile()
    with pytest.raises(ValueError):
        old.decrypt(rotated, owner_id=42)


def test_legacy_and_missing_keys_fail_closed():
    crypto = ProfileCrypto(secrets.token_bytes(32))
    with pytest.raises(ValueError, match="migration required"):
        crypto.decrypt(b"PP2" + secrets.token_bytes(48), owner_id=42)
    old = ProfileCrypto(secrets.token_bytes(32), kek_id="old")
    envelope = old.encrypt(_profile(), owner_id=42)
    with pytest.raises(ValueError, match="KEK unavailable"):
        crypto.decrypt(envelope, owner_id=42)


def test_systemd_credential_keyring_rotation(tmp_path, monkeypatch):
    old_key, new_key = secrets.token_bytes(32), secrets.token_bytes(32)
    old_envelope = ProfileCrypto(old_key).encrypt(_profile(), owner_id=42)
    ring = {"active": "2", "keys": {
        "1": base64.urlsafe_b64encode(old_key).decode(),
        "2": base64.urlsafe_b64encode(new_key).decode(),
    }}
    (tmp_path / "profile_kek").write_text(json.dumps(ring), encoding="ascii")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    crypto = ProfileCrypto.from_environment()
    assert crypto.decrypt(old_envelope, owner_id=42) == _profile()
    rotated = crypto.rewrap(old_envelope, owner_id=42)
    assert ProfileCrypto(new_key, kek_id="2").decrypt(rotated, owner_id=42) == _profile()


def test_keyring_rejects_reuse_of_active_id_with_different_key():
    with pytest.raises(ValueError, match="Conflicting KEK"):
        ProfileCrypto(b"a" * 32, kek_id="1", old_keys={"1": b"b" * 32})
    with pytest.raises(ValueError, match="Invalid KEK identifier"):
        ProfileCrypto(b"a" * 32, old_keys={"": b"b" * 32})


@pytest.mark.parametrize("source", ["credential", "environment"])
def test_duplicate_keyring_members_fail_closed(source, tmp_path, monkeypatch):
    first = base64.urlsafe_b64encode(b"a" * 32).decode()
    second = base64.urlsafe_b64encode(b"b" * 32).decode()
    ambiguous = '{"1":"' + first + '","1":"' + second + '"}'
    monkeypatch.setenv("PROFILE_ENCRYPTION_KEY", first)
    monkeypatch.setenv("PROFILE_ENCRYPTION_ACTIVE_KEK", "1")
    if source == "credential":
        (tmp_path / "profile_kek").write_text(
            '{"active":"1","keys":' + ambiguous + '}', encoding="ascii")
        monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    else:
        monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        monkeypatch.setenv("PROFILE_ENCRYPTION_KEYS", ambiguous)
    with pytest.raises(RuntimeError, match="invalid"):
        ProfileCrypto.from_environment()


@pytest.mark.parametrize("document", [
    '{"active":"1","keys":[]}',
    '{"active":[],"keys":{}}',
    '{"active":"1","keys":{},"unknown":true}',
    '{"active":"1","active":"2","keys":{}}',
])
def test_malformed_systemd_keyring_never_falls_back(document, tmp_path, monkeypatch):
    (tmp_path / "profile_kek").write_text(document, encoding="ascii")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PROFILE_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"a" * 32).decode())
    with pytest.raises(RuntimeError, match="credential is invalid"):
        ProfileCrypto.from_environment()


def test_checkout_result_and_profile_purpose_cannot_be_interchanged():
    crypto = ProfileCrypto(secrets.token_bytes(32))
    envelope = crypto.encrypt(_profile(), owner_id=42, purpose="checkout-result")
    with pytest.raises(ValueError, match="purpose mismatch"):
        crypto.decrypt(envelope, owner_id=42)
    assert crypto.decrypt(envelope, owner_id=42, purpose="checkout-result") == _profile()


@pytest.fixture(autouse=True)
def isolated_key_environment(monkeypatch):
    for name in ("PROFILE_REQUIRE_SYSTEMD_CREDENTIAL", "CREDENTIALS_DIRECTORY",
                 "PROFILE_ENCRYPTION_KEY", "PROFILE_ENCRYPTION_KEYS",
                 "PROFILE_ENCRYPTION_ACTIVE_KEK"):
        monkeypatch.delenv(name, raising=False)


def test_required_credential_never_falls_back_to_environment(isolated_key_environment, monkeypatch):
    monkeypatch.setenv("PROFILE_REQUIRE_SYSTEMD_CREDENTIAL", "1")
    monkeypatch.setenv("PROFILE_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"a" * 32).decode())
    with pytest.raises(RuntimeError, match="credential is required"):
        ProfileCrypto.from_environment()


@pytest.mark.parametrize("name", ["PROFILE_ENCRYPTION_KEY", "PROFILE_ENCRYPTION_KEYS",
                                  "PROFILE_ENCRYPTION_ACTIVE_KEK"])
def test_required_credential_rejects_environment_copies(name, isolated_key_environment, tmp_path, monkeypatch):
    (tmp_path / "profile_kek").write_bytes(base64.urlsafe_b64encode(b"a" * 32))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PROFILE_REQUIRE_SYSTEMD_CREDENTIAL", "1")
    monkeypatch.setenv(name, "")
    with pytest.raises(RuntimeError, match="environment variables are forbidden"):
        ProfileCrypto.from_environment()


def test_required_credential_uses_existing_key_and_reads_old_ciphertext(
        isolated_key_environment, tmp_path, monkeypatch):
    key = b"a" * 32
    envelope = ProfileCrypto(key).encrypt(_profile(), owner_id=42)
    (tmp_path / "profile_kek").write_bytes(base64.urlsafe_b64encode(key))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PROFILE_REQUIRE_SYSTEMD_CREDENTIAL", "1")
    assert ProfileCrypto.from_environment().decrypt(envelope, owner_id=42) == _profile()


def test_required_credential_missing_file_fails_closed(isolated_key_environment, tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PROFILE_REQUIRE_SYSTEMD_CREDENTIAL", "1")
    with pytest.raises(RuntimeError, match="credential is invalid"):
        ProfileCrypto.from_environment()


def test_invalid_credential_policy_is_not_silently_disabled(isolated_key_environment, monkeypatch):
    monkeypatch.setenv("PROFILE_REQUIRE_SYSTEMD_CREDENTIAL", "true")
    with pytest.raises(RuntimeError, match="Invalid profile credential policy"):
        ProfileCrypto.from_environment()


def test_oversized_credential_fails_closed(tmp_path, monkeypatch):
    (tmp_path / "profile_kek").write_bytes(b"x" * 8193)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PROFILE_REQUIRE_SYSTEMD_CREDENTIAL", "1")
    with pytest.raises(RuntimeError, match="credential is invalid"):
        ProfileCrypto.from_environment()


@pytest.mark.parametrize("name,value", [
    ("PROFILE_ENCRYPTION_KEYS", "{invalid-secret-json"),
    ("PROFILE_ENCRYPTION_KEY", "invalid-secret-base64"),
])
def test_invalid_legacy_key_config_suppresses_exception_chain(name, value, monkeypatch):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError) as err:
        ProfileCrypto.from_environment()
    assert err.value.__cause__ is None
    assert err.value.__suppress_context__
    assert value not in str(err.value)
