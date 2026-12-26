# shellcheck shell=bash
# Building, shipping and proving the Go packet engine (#733). Sourced by
# scripts/deploy-openwrt.sh, which defines ssh_run, say, die and sha256_of.
#
# THE ENGINE LIVES INSIDE THE PACKAGE, at zippie/bin/zippie-datapath, where
# go_datapath.py looks for it. The rollback snapshot is a copy of the package, so
# a deploy that is undone gets its old engine back, or none if it had none.

ENGINE_SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/travel/datapath-go"

# The toolchain for a runner that has none: the release go.mod asks for, with the
# checksums published at https://go.dev/dl/.
GO_RELEASE=go1.21.13
GO_SHA256_AMD64=502fc16d5910562461e6a6631fb6377de2322aad7304bf2bcd23500ba9dab4a7
GO_SHA256_ARM64=2ca2d70dc9c84feef959eb31f2a5aac33eefd8c97fe48f1548886d737bffabd4

# The Go name of the router's processor, or nothing for one we do not build for.
# Such a router keeps the Python engine, which is the default everywhere.
engine_arch() {
  case "$(ssh_run "uname -m")" in
    aarch64) echo arm64 ;;
    x86_64)  echo amd64 ;;
    *)       echo "" ;;
  esac
}

# go_tool DIR: print a usable `go`, fetching the pinned one into DIR if needed.
go_tool() {
  if go version >/dev/null 2>&1; then command -v go; return; fi
  local arch want archive="$1/go.tar.gz"
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64)  arch=amd64 want="${GO_SHA256_AMD64}" ;;
    Linux-aarch64) arch=arm64 want="${GO_SHA256_ARM64}" ;;
    *) die "building the engine needs Go 1.21 or newer on this machine. NOTHING has been changed." ;;
  esac
  curl -fsSL --retry 3 -o "${archive}" "https://go.dev/dl/${GO_RELEASE}.linux-${arch}.tar.gz" \
    || die "could not download ${GO_RELEASE}. NOTHING has been changed."
  [[ "$(sha256_of "${archive}")" == "${want}" ]] \
    || die "${GO_RELEASE} does not match its published checksum. NOTHING has been changed."
  tar xzf "${archive}" -C "$1"
  echo "$1/go/bin/go"
}

# build_engine ARCH DIR: sets ENGINE_BIN and ENGINE_SHA. Static, and the same
# bytes for the same commit and toolchain wherever it is built.
build_engine() {
  local go
  mkdir -p "$2"
  go="$(go_tool "$2")" || exit 1
  ENGINE_BIN="$2/zippie-datapath"
  (cd "${ENGINE_SRC}" && CGO_ENABLED=0 GOOS=linux GOARCH="$1" "${go}" build \
    -trimpath -buildvcs=false -ldflags "-s -w -buildid= -X main.commit=${COMMIT}" \
    -o "${ENGINE_BIN}" ./cmd/zippie-datapath) \
    || die "the engine does not build. NOTHING has been changed."
  ENGINE_SHA="$(sha256_of "${ENGINE_BIN}")"
}

# The flash holds the package, its snapshot, the new engine beside the old one,
# and one more package if the rollback fires. A flash that fills up half way is
# the one failure the rollback cannot undo.
check_engine_space() {
  local free need
  need=$(( ($(wc -c < "${ENGINE_BIN}") * 4 + 1023) / 1024 ))
  free="$(ssh_run "df -Pk ${REMOTE_ROOT} 2>/dev/null || df -Pk /" | awk 'NR == 2 {print $4}')"
  [[ "${free}" =~ ^[0-9]+$ ]] || die "could not read the router's free flash. NOTHING has been changed."
  [[ "${free}" -ge "${need}" ]] \
    || die "the router has ${free} KiB of free flash and the engine needs ${need} KiB, counting
  the rollback's copies. NOTHING has been changed."
  echo "  flash: ${free} KiB free, ${need} KiB needed"
}

# ship_engine: copy it aside, check the sum, RUN IT ONCE, and only then move it
# into place. The run is what a checksum cannot prove: that this processor and
# this kernel accept it. The commit it prints proves which tree it came from.
ship_engine() {
  local dir="${REMOTE_PKG}/bin" got ran
  local new="${dir}/zippie-datapath.new"
  ssh_run "mkdir -p ${dir}"
  ssh_run "cat > ${new}" < "${ENGINE_BIN}" || true
  got="$(ssh_run "sha256sum ${new} 2>/dev/null | cut -d' ' -f1")"
  if [[ "${got}" != "${ENGINE_SHA}" ]]; then
    ssh_run "rm -f ${new}"
    die "the engine differs after the copy (want ${ENGINE_SHA}, got ${got:-nothing}).
  Agent NOT restarted."
  fi
  # Only stdout is compared. A warning from ssh stays on the deploy's own stderr.
  ran="$(ssh_run "chmod 0755 ${new} && ${new} -version" || true)"
  if [[ "${ran}" != "zippie-datapath ${COMMIT} "* ]]; then
    ssh_run "rm -f ${new}"
    die "the engine does not run on the router, or is not commit ${COMMIT}: '${ran}'.
  Agent NOT restarted."
  fi
  ssh_run "mv ${new} ${dir}/zippie-datapath"
  echo "  ${ran}"
  echo "  sha256 ${ENGINE_SHA}"
}
