#!/usr/bin/env bash
set -euo pipefail

# Build Android JNI shared libraries (`libclient_app_android.so` for arm64-v8a and x86_64)
# via `cargo-ndk`, assemble the debug APK via Gradle Wrapper (`./gradlew assembleDebug`),
# and verify APK ABIs, AndroidManifest.xml, byte size, SHA-256, and signature status.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
ANDROID_DIR="${WORKSPACE_ROOT}/android"
JNILIBS_DIR="${ANDROID_DIR}/app/src/main/jniLibs"

export ANDROID_HOME="${ANDROID_HOME:-/home/spark/Android/Sdk}"
export ANDROID_NDK_HOME="${ANDROID_NDK_HOME:-${ANDROID_HOME}/ndk/30.0.16248370}"
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-${WORKSPACE_ROOT}/target}"
export TMPDIR="${TMPDIR:-${HOME}/.tmp}"
mkdir -p "${TMPDIR}"

SKIP_APK=0
CLEAN_JNILIBS=0
RELEASE=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Options:
  --skip-apk       Skip Gradle assembleDebug even if Gradle Wrapper is present
  --release        Assemble signed release APK (assembleRelease) instead of debug
  --clean-jnilibs  Remove generated .so files after APK assembly and verification
  -h, --help       Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-apk)
      SKIP_APK=1
      shift
      ;;
    --release)
      RELEASE=1
      shift
      ;;
    --clean-jnilibs)
      CLEAN_JNILIBS=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[build-android-apk] Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if ! command -v cargo-ndk >/dev/null 2>&1; then
  echo "[build-android-apk] ERROR: cargo-ndk is not installed." >&2
  exit 1
fi

if [[ ! -d "${ANDROID_NDK_HOME}" ]]; then
  echo "[build-android-apk] ERROR: ANDROID_NDK_HOME not found: ${ANDROID_NDK_HOME}" >&2
  exit 1
fi

echo "[build-android-apk] Building client-app-android (release) for arm64-v8a and x86_64..."
echo "[build-android-apk] ANDROID_HOME=${ANDROID_HOME}"
echo "[build-android-apk] ANDROID_NDK_HOME=${ANDROID_NDK_HOME}"
echo "[build-android-apk] CARGO_TARGET_DIR=${CARGO_TARGET_DIR}"

mkdir -p "${JNILIBS_DIR}"

(
  cd "${WORKSPACE_ROOT}"
  cargo ndk \
    -t arm64-v8a \
    -t x86_64 \
    -o android/app/src/main/jniLibs \
    build --release -p client-app-android
)

sha256_of() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "${file}" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "${file}" | awk '{print $1}'
  else
    echo "unavailable"
  fi
}

format_mib() {
  local bytes="$1"
  awk -v b="${bytes}" 'BEGIN { printf "%.3f MiB (%.1f KiB)", b / 1048576.0, b / 1024.0 }'
}

echo "[build-android-apk] Native JNI library artifacts:"
for abi in arm64-v8a x86_64; do
  so_path="${JNILIBS_DIR}/${abi}/libclient_app_android.so"
  if [[ ! -f "${so_path}" ]]; then
    echo "[build-android-apk] ERROR: Expected JNI artifact missing: ${so_path}" >&2
    exit 1
  fi
  raw_bytes="$(wc -c < "${so_path}" | tr -d '[:space:]')"
  digest="$(sha256_of "${so_path}")"
  echo "  - ${abi}/libclient_app_android.so : ${raw_bytes} bytes ($(format_mib "${raw_bytes}"))  sha256=${digest}"
done

if [[ "${SKIP_APK}" -eq 0 ]]; then
  GRADLE_CMD=""
  if [[ -x "${ANDROID_DIR}/gradlew" ]]; then
    GRADLE_CMD="${ANDROID_DIR}/gradlew"
  elif command -v gradle >/dev/null 2>&1; then
    GRADLE_CMD="$(command -v gradle)"
  fi

  if [[ -n "${GRADLE_CMD}" ]]; then
    # Ensure Gradle JVM has a readable CA truststore when the system JDK cacerts symlink is absent.
    JAVA_CACERTS="$(dirname "$(dirname "$(readlink -f "$(command -v java)")")")/lib/security/cacerts"
    if [[ ! -r "${JAVA_CACERTS}" && -r "/etc/ssl/certs/ca-certificates.crt" ]]; then
      USER_TRUSTSTORE="${TMPDIR}/aiagent-gradle-cacerts.p12"
      if [[ ! -f "${USER_TRUSTSTORE}" ]]; then
        python3 - "${USER_TRUSTSTORE}" <<'PYTRUST'
import os, subprocess, tempfile, sys
truststore = sys.argv[1]
java_code = r"""
import java.io.*;
import java.security.KeyStore;
import java.security.cert.Certificate;
import java.security.cert.CertificateFactory;
import java.util.Collection;
public class MakeTrustStore {
    public static void main(String[] args) throws Exception {
        KeyStore ks = KeyStore.getInstance("PKCS12");
        ks.load(null, "changeit".toCharArray());
        CertificateFactory cf = CertificateFactory.getInstance("X.509");
        try (InputStream in = new FileInputStream(args[0])) {
            Collection<? extends Certificate> certs = cf.generateCertificates(in);
            int i = 0;
            for (Certificate c : certs) ks.setCertificateEntry("ca-" + (i++), c);
        }
        try (OutputStream out = new FileOutputStream(args[1])) {
            ks.store(out, "changeit".toCharArray());
        }
    }
}
"""
with tempfile.TemporaryDirectory() as td:
    src_path = os.path.join(td, "MakeTrustStore.java")
    with open(src_path, "w") as f:
        f.write(java_code)
    subprocess.run(["javac", src_path], check=True)
    subprocess.run(["java", "-cp", td, "MakeTrustStore", "/etc/ssl/certs/ca-certificates.crt", truststore], check=True)
PYTRUST
      fi
      export GRADLE_OPTS="${GRADLE_OPTS:-} -Djavax.net.ssl.trustStore=${USER_TRUSTSTORE} -Djavax.net.ssl.trustStorePassword=changeit -Djavax.net.ssl.trustStoreType=PKCS12"
    fi
    if [[ "${RELEASE}" -eq 1 ]]; then
      GRADLE_TASK="assembleRelease"
      APK_PATH="${ANDROID_DIR}/app/build/outputs/apk/release/app-release.apk"
    else
      GRADLE_TASK="assembleDebug"
      APK_PATH="${ANDROID_DIR}/app/build/outputs/apk/debug/app-debug.apk"
    fi
    echo "[build-android-apk] Running Gradle ${GRADLE_TASK} via ${GRADLE_CMD}..."
    (
      cd "${ANDROID_DIR}"
      "${GRADLE_CMD}" --no-daemon "${GRADLE_TASK}"
    )
    if [[ ! -f "${APK_PATH}" ]]; then
      echo "[build-android-apk] ERROR: Expected APK missing: ${APK_PATH}" >&2
      exit 1
    fi
    apk_bytes="$(wc -c < "${APK_PATH}" | tr -d '[:space:]')"
    apk_sha256="$(sha256_of "${APK_PATH}")"
    echo "[build-android-apk] Debug APK built: ${APK_PATH}"
    echo "  - Size   : ${apk_bytes} bytes ($(format_mib "${apk_bytes}"))"
    echo "  - SHA-256: ${apk_sha256}"

    echo "[build-android-apk] Verifying APK contents (ABIs + AndroidManifest.xml)..."
    python3 - "${APK_PATH}" <<'PY'
import sys, zipfile
apk = sys.argv[1]
required = [
    "AndroidManifest.xml",
    "lib/arm64-v8a/libclient_app_android.so",
    "lib/x86_64/libclient_app_android.so",
]
with zipfile.ZipFile(apk, "r") as zf:
    names = set(zf.namelist())
    missing = [r for r in required if r not in names]
    if missing:
        print(f"[build-android-apk] ERROR: APK missing required entries: {missing}", file=sys.stderr)
        sys.exit(1)
    for r in required:
        info = zf.getinfo(r)
        print(f"  - APK entry OK: {r} ({info.file_size} bytes, compressed {info.compress_size} bytes)")
PY

    APKSIGNER="$(find "${ANDROID_HOME}/build-tools" -maxdepth 2 -name apksigner 2>/dev/null | sort -V | tail -n 1 || true)"
    if [[ -x "${APKSIGNER}" ]]; then
      echo "[build-android-apk] Verifying APK signature via apksigner..."
      "${APKSIGNER}" verify --print-certs "${APK_PATH}"
    fi
  else
    echo "[build-android-apk] ERROR: Neither ${ANDROID_DIR}/gradlew nor system gradle found." >&2
    exit 1
  fi
fi

if [[ "${CLEAN_JNILIBS}" -eq 1 ]]; then
  rm -rf "${JNILIBS_DIR}"
  echo "[build-android-apk] Cleaned ${JNILIBS_DIR}"
fi
