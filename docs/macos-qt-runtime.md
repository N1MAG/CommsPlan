# CommsPlan's macOS 15 Qt runtime

CommsPlan uses released Qt for Python 6.12.1 with monolithic PySide6 and
shiboken6 bindings built for Intel and Apple Silicon. The stock split
PySide6-Essentials/Addons wheels are not interchangeable with this runtime.
Linux and Windows use their separately pinned runtimes.

The precise distribution files, sizes and SHA-256 hashes are in
[`freqinout/data/macos_qt_runtime.json`](../freqinout/data/macos_qt_runtime.json).
Setup verifies the archive, wheels and installed native files. Do not replace
an existing hosted artifact with different bytes under the same identity.

## Upstream sources and licenses

- Qt for Python: <https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.12.1-src/>
- Qt modules: <https://download.qt.io/official_releases/qt/6.12/6.12.1/submodules/>
- Qt SDK modules: <https://download.qt.io/online/qtsdkrepository/mac_x64/desktop/qt6_6121/>
- Python: <https://www.python.org/ftp/python/3.11.18/>
- tomli: <https://pypi.org/project/tomli/2.5.0/>

The Qt for Python source archive used for this build has SHA-256
`0aa1cc6fccad1a3d326c01a793597d2c7cc9c81a9da2c2dd37e5d0bab04f2300`.
Qt Location 6.12.1 source has SHA-256
`2bf9c9f48550412b2d4d18f3fa7bacd9af9a236a88a1376dc5741be2f6f9eb7b`.
The Python 3.11.18 source archive has SHA-256
`9120e0a653868f6e3698d36cdd99e5a58903ec9469e448f21d98f7b16d8fa290`.

Qt license texts, exceptions and source references are included in the runtime
archive and [`assets/licenses/qt`](../assets/licenses/qt). Upstream sources were
not patched to alter deployment load commands. The included commercial-license
reference does not grant a commercial Qt license.

## Recorded build approach

Use an isolated Qt 6.12.1 SDK, universal libclang 20.1.3, a Python 3.11 build
environment, Xcode and the macOS 15.4 SDK. Keep unrelated package-manager Qt
headers and libraries out of CMake's search paths. The SDK includes Qt Base,
Declarative, Svg, Tools, Positioning and SerialPort. Build Qt Location from its
released source against that same SDK for `x86_64;arm64`, with deployment target
15.0. Generator tools are build dependencies, not application runtime packages.

With paths set to your own build workspace, the recorded binding build was:

```sh
export LLVM_INSTALL_DIR="$BUILD_ROOT/llvm/libclang"
export CMAKE_PREFIX_PATH="$QT_SDK:$LLVM_INSTALL_DIR"
export CMAKE_TOOLCHAIN_FILE="$BUILD_ROOT/isolated-toolchain.cmake"
cd "$PYSIDE_SOURCE"
"$BUILD_PYTHON" setup.py bdist_wheel \
  --ignore-git --standalone --no-qt-tools --limited-api=yes \
  --qtpaths="$QT_SDK/bin/qtpaths" \
  --macos-deployment-target=15.0 --macos-sysroot="$MACOS_SDK" \
  '--macos-arch=x86_64;arm64' \
  --module-subset=Core,Gui,Widgets,Network,OpenGL,OpenGLWidgets,PrintSupport,Svg,Qml,Quick,QuickControls2,QuickWidgets,Test,Positioning,Location \
  --parallel=4
```

The toolchain file explicitly selects the isolated SDK and LLVM roots and excludes
unrelated Qt installations. Before packaging, unused SQL drivers requiring
external database SDKs were excluded; required Positioning/NMEA/SerialPort
dependencies were retained. Build wheels are not assumed bit-for-bit reproducible
on another toolchain: any rebuilt bytes need new hashes and qualification.

## Verification and limits

Check both architecture slices' deployment targets and dependency closure, exact
installed distributions, plugin/QML roots, Map rendering, repeated native UI
lifecycles, source installation/rollback and frozen package installation. A binary
deployment target is not evidence of execution on that OS. Runtime construction
and local Apple Silicon checks are separate from actual macOS 15/Intel execution
and release qualification.

Before release, local builder paths are removed from the bindings. Apple
`strip -S` removes debug/object provenance from QtCore and QtPositioning, after
which both modules are ad-hoc signed again. QtTest is rebuilt from the same
unmodified generated sources with the original Xcode toolchain, SDK and ABI;
compiler `-ffile-prefix-map` options map SDK filenames to `/qt-sdk` and binding
filenames to `/qt-bindings`. Its loader-relative search paths are supplied at
link time. No deployment load commands are rewritten. All architecture slices,
exports, dependencies and deployment metadata are checked against the originals.

Unneeded cached Python bytecode is omitted from the wheels and their RECORD
hashes are regenerated. Frozen apps omit pip's local `direct_url.json` install
receipts while retaining distribution metadata and licenses. These changes have
new archive and wheel hashes and undergo fresh runtime/package qualification.
Upstream Qt components may retain Qt's own build-service diagnostic paths; these
are not the CommsPlan maintainer's account, workspace or operator profile.

Archive hosting and public release are separate maintainer actions. Source setup
can use an approved local wheelhouse or archive before an HTTPS host is configured.
It must never substitute arbitrary PyPI wheels when the verified runtime is absent.
