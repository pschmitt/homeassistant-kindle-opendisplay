# Inkwell image for Paperwhite 4

The Nix build uses the pinned [Paperwhite 4 port of Inkwell][inkwell] and
the static ARMv7 OpenDisplay receiver. The Kindle must already support
Inkwell. See the upstream install and recovery instructions for the
Kindle OS and boot hook.

[inkwell]: https://github.com/akaped/Inkwell/tree/29cc6d02c14c6897fe47356d228b318c846fdfcd

## Build

```sh
nix build '.#inkwell-pw4'
(cd result && sha256sum -c SHA256SUMS)
```

`result/Inkwell-Paperwhite4-OpenDisplay.zip` contains `linux/` and
`documents/` in the upstream release layout. The archive includes the
receiver and its startup hook. The first run generates the BLE identity and
shared control key and writes the default TOML settings inside the Inkwell
filesystem. Add your own Wi-Fi and SSH configuration using the upstream
instructions. Device keys, addresses, and user configuration belong on the
Kindle.

OpenDisplay starts before Inkwell Home. Its launcher retains the panel and
restarts an exited receiver. The boot hook restarts the launcher if it exits.
Set `opendisplay = false` and reload the launcher to return to Inkwell Home. See the [device settings](opendisplay-ble.md#device-settings)
for autostart, power policy, and timed sleep.

For an existing installation, build just the receiver with
`nix build '.#kindle-armv7'`. Copy the binary to the device and use
its built-in `--install` command. The installer preserves an existing
BLE identity, key, and TOML settings. See the
[Kindle setup guide](opendisplay-ble.md#install-on-the-kindle).

## Validation

CI exercises the ARMv7 binary with an emulated Cortex-A9 and two virtual
BLE controllers. It tests encrypted controls, command replay rejection,
full compressed image upload, and reconnect. The ext3 image build checks
the filesystem and verifies that it contains the receiver and has no BLE
identity or control key.

The v0.7.0 image and rollback were tested on the Paperwhite 4. The
v0.8.0 image passed CI, and its Rust installer and boot hook were tested
as an in-place upgrade on the device. See the
[tested device notes](tested-device.md) for the results. Keep a copy of
your working image and its device-local data when installing a replacement.
