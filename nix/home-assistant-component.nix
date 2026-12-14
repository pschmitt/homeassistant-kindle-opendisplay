{
  lib,
  buildHomeAssistantComponent,
}:
let
  manifest = lib.importJSON ../custom_components/kindle_inkwell/manifest.json;
in
buildHomeAssistantComponent {
  owner = "pschmitt";
  domain = "kindle_inkwell";
  inherit (manifest) version;

  src = lib.fileset.toSource {
    root = ../.;
    fileset = ../custom_components;
  };

  meta = {
    description = "Home Assistant custom component: Kindle Inkwell";
    homepage = "https://github.com/pschmitt/homeassistant-kindle-opendisplay";
    changelog = "https://github.com/pschmitt/homeassistant-kindle-opendisplay/releases";
    license = lib.licenses.gpl3Only;
    platforms = lib.platforms.linux;
  };
}
