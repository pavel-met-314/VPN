# Android distribution licenses and sources

The Family VPN Android client is distributed under GPL-3.0-or-later;
see LICENSE. This declaration applies to android-poc/, not to other
components in this repository.

The VPN core is sing-box 1.14.2 by nekohasekai and the SagerNet contributors,
licensed under GPL-3.0-or-later with the upstream naming notice.
The original notice and GPL text are included in the APK assets/licenses/.
Family VPN is an independent application and does not imply endorsement
by SagerNet.

Core source commit: af6e64c3b69e6132ebaee0e1a3d24e93903f6709.
Source: https://github.com/SagerNet/sing-box/tree/af6e64c3b69e6132ebaee0e1a3d24e93903f6709

Each APK release includes a source bundle containing this Android client,
the pinned core sources, dependency manifests and build instructions.
Third-party dependencies retain their respective licenses.
The Gradle wrapper retains its Apache-2.0 copyright notice.

The signed XHTTP pilot APK also includes the unmodified Android arm64
binary of Xray-core v26.11.9, licensed under the Mozilla Public License
2.0. The license and source notice are embedded in `assets/licenses/`.
Corresponding source: https://github.com/XTLS/Xray-core/tree/v26.11.9
