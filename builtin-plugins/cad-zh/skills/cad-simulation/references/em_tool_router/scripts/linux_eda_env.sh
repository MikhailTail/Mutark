#!/bin/bash
# Environment initialization helper for commercial EDA tools on Linux.
# Dynamically discovers Ansys Electronics Desktop, Keysight ADS, and Cadence
# Sigrity from active env vars, PATH, or standard installation roots without
# hardcoding release years or library versions.

# 1. Ansys Electronics Desktop (AEDT)
_aedt_root="${AEDT_INSTALL_DIR:-}"
_aedt_root_var=""
if [[ -z "$_aedt_root" ]]; then
  for _var in $(env | awk -F= '/^ANSYSEM_ROOT[0-9]+=/ {print $1}' | sort -Vr) \
    $(env | awk -F= '/^AWP_ROOT[0-9]+=/ {print $1}' | sort -Vr); do
    _val="${!_var:-}"
    if [[ -d "$_val/AnsysEM" ]]; then
      _aedt_root="$_val/AnsysEM"
      break
    elif [[ -d "$_val" ]]; then
      _aedt_root="$_val"
      if [[ "$_var" == ANSYSEM_ROOT* ]]; then
        _aedt_root_var="$_var"
      fi
      break
    fi
  done
fi
if [[ -z "$_aedt_root" ]] && command -v ansysedt >/dev/null 2>&1; then
  _aedt_bin="$(command -v ansysedt)"
  _aedt_bin_dir="$(dirname "$(readlink -f "$_aedt_bin" 2>/dev/null || printf '%s' "$_aedt_bin")")"
  case "$_aedt_bin_dir" in
    /bin|/sbin|/usr/bin|/usr/sbin|/usr/local/bin|/usr/local/sbin) ;;
    *) _aedt_root="$_aedt_bin_dir" ;;
  esac
fi
if [[ -z "$_aedt_root" ]]; then
  _aedt_cands=()
  for _d in \
    "$HOME"/ansys_inc/v*/v*/AnsysEM \
    "$HOME"/ansys_inc/v*/AnsysEM \
    /opt/ansys_inc/v*/v*/AnsysEM \
    /opt/ansys_inc/v*/AnsysEM \
    /opt/AnsysEM/v* \
    /usr/local/ansys_inc/v*/AnsysEM; do
    if [[ -d "$_d" && -x "$_d/ansysedt" ]]; then
      _aedt_cands+=("$_d")
    fi
  done
  if (( ${#_aedt_cands[@]} > 0 )); then
    _aedt_root="$(printf '%s\n' "${_aedt_cands[@]}" | sort -V | tail -n 1)"
  fi
fi
if [[ -n "$_aedt_root" && -d "$_aedt_root" ]]; then
  export AEDT_INSTALL_DIR="$_aedt_root"
  if [[ "$_aedt_root" =~ /v([0-9]{3})(/|$) ]]; then
    _aedt_ver="${BASH_REMATCH[1]}"
    _aedt_root_var="ANSYSEM_ROOT${_aedt_ver}"
    if [[ -z "${!_aedt_root_var:-}" ]]; then
      export "${_aedt_root_var}=$_aedt_root"
    fi
  fi
  export PATH="$AEDT_INSTALL_DIR:$PATH"
  export ANS_IGNOREOS=1
  export ANS_NODEPCHECK=1
  if [[ -f "/usr/lib/x86_64-linux-gnu/libX11.so.6" ]]; then
    export LD_PRELOAD="/usr/lib/x86_64-linux-gnu/libX11.so.6${LD_PRELOAD:+:$LD_PRELOAD}"
  fi
fi

# 2. Keysight ADS
_ads_root="${HPEESOF_DIR:-${ADS_INSTALL_DIR:-}}"
if [[ -z "$_ads_root" ]] && command -v hpeesofsim >/dev/null 2>&1; then
  _ads_bin="$(command -v hpeesofsim)"
  _ads_bin_dir="$(dirname "$(readlink -f "$_ads_bin" 2>/dev/null || printf '%s' "$_ads_bin")")"
  case "$_ads_bin_dir" in
    /bin|/sbin|/usr/bin|/usr/sbin|/usr/local/bin|/usr/local/sbin) ;;
    *) _ads_root="$(dirname "$_ads_bin_dir")" ;;
  esac
fi
if [[ -z "$_ads_root" ]]; then
  _ads_cands=()
  for _d in \
    "$HOME"/ADS* \
    "$HOME"/keysight/ADS* \
    /opt/keysight/ADS* \
    /opt/ADS* \
    /usr/local/keysight/ADS*; do
    if [[ -d "$_d" && ( -x "$_d/bin/hpeesofsim" || -x "$_d/bin/ads" ) ]]; then
      _ads_cands+=("$_d")
    fi
  done
  if (( ${#_ads_cands[@]} > 0 )); then
    _ads_root="$(printf '%s\n' "${_ads_cands[@]}" | sort -V | tail -n 1)"
  fi
fi
if [[ -n "$_ads_root" && -d "$_ads_root" ]]; then
  export HPEESOF_DIR="$_ads_root"
  export PATH="$HPEESOF_DIR/bin:$PATH"
fi

# 3. Cadence Sigrity
# Place ~/.local/lib/eda_compat and system libs before Sigrity libs so bundled
# vendor runtime libraries do not shadow system libc/libm.
_sigrity_root="${SIGRITY_ROOT:-${SIGRITY_HOME:-${SIGRITY_INSTALL_DIR:-}}}"
if [[ -z "$_sigrity_root" ]]; then
  _sigrity_cands=()
  for _d in \
    /opt/cadence/SIGRITY* \
    /opt/cadence/Sigrity* \
    /usr/local/cadence/SIGRITY* \
    "$HOME"/cadence/SIGRITY*; do
    if [[ -d "$_d" && ( -d "$_d/tools/bin" || -d "$_d/tools.lnx86/bin" ) ]]; then
      _sigrity_cands+=("$_d")
    fi
  done
  if (( ${#_sigrity_cands[@]} > 0 )); then
    _sigrity_root="$(printf '%s\n' "${_sigrity_cands[@]}" | sort -V | tail -n 1)"
  fi
fi
if [[ -n "$_sigrity_root" && -d "$_sigrity_root" ]]; then
  export SIGRITY_ROOT="$_sigrity_root"
  export PATH="$SIGRITY_ROOT/tools/bin:$SIGRITY_ROOT/tools.lnx86/bin:$PATH"
  _cuda_cands=()
  for _d in "$SIGRITY_ROOT"/tools/TPtools/cuda*/lib64; do
    if [[ -d "$_d" ]]; then
      _cuda_cands+=("$_d")
    fi
  done
  _cuda_lib=""
  if (( ${#_cuda_cands[@]} > 0 )); then
    _cuda_lib="$(printf '%s\n' "${_cuda_cands[@]}" | sort -V | tail -n 1)"
  fi
  _sigrity_ld="$HOME/.local/lib/eda_compat:/usr/lib/x86_64-linux-gnu:$SIGRITY_ROOT/tools/Qt/v5/64bit/lib:$SIGRITY_ROOT/tools/lib/64bit:$SIGRITY_ROOT/tools/lib/rpath/64bit:$SIGRITY_ROOT/tools/bin:$SIGRITY_ROOT/share/oa/lib/lnx86/opt:$SIGRITY_ROOT/openmpi/lib:$SIGRITY_ROOT/tools/TPtools/tbb/lib64"
  if [[ -n "$_cuda_lib" && -d "$_cuda_lib" ]]; then
    _sigrity_ld="$_sigrity_ld:$_cuda_lib"
  fi
  export LD_LIBRARY_PATH="$_sigrity_ld${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi

echo "[linux_eda_env] EDA environment configured:"
echo "  AEDT_INSTALL_DIR: ${AEDT_INSTALL_DIR:-unset}"
if [[ -n "$_aedt_root_var" ]]; then
  echo "  ${_aedt_root_var}: ${!_aedt_root_var}"
fi
echo "  HPEESOF_DIR:      ${HPEESOF_DIR:-unset}"
echo "  SIGRITY_ROOT:     ${SIGRITY_ROOT:-unset}"

unset _aedt_root _aedt_root_var _aedt_ver _aedt_cands _aedt_bin _aedt_bin_dir \
  _ads_root _ads_cands _ads_bin _ads_bin_dir \
  _sigrity_root _sigrity_cands _cuda_cands _cuda_lib _sigrity_ld _var _val _d
