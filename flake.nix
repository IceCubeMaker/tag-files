# flake.nix
# tag-files — tag-first file management. Two frontends over the same idea:
#   packages.tagbrowser  the TUI (textual)
#   packages.tagfiles    the GUI (PySide6/Qt WebEngine window onto a stdlib server)
# `nix run .#tagbrowser`, `nix run .#tagfiles`.
{
  description = "tag-files — browse files by tag instead of by folder (TUI + GUI)";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;

      mkTagbrowser =
        pkgs:
        let
          inherit (pkgs) lib;
          py = pkgs.python3Packages;
          # whisper.cpp's small English model, so local transcription works with
          # no runtime download. Exposed as WHISPER_MODEL, the config default.
          whisperModel = pkgs.fetchurl {
            url = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin";
            hash = "sha256-oDd5yG3zMjB19eeWyyzlAp8A7Ihp7uP9+4l6/jbG0AI=";
          };
        in
        py.buildPythonApplication {
          pname = "tagbrowser";
          version = "0.1.0";
          pyproject = true;

          src = ./tagbrowser;

          nativeBuildInputs = [
            py.setuptools
            pkgs.makeWrapper
          ];

          propagatedBuildInputs = [
            py.textual
            py.textual-image
            py.pillow
            py.httpx
            py.tomli-w
          ];

          # The preview pane uses ffmpeg/ffprobe (video thumbnails, media
          # metadata) and pandoc + pdftotext (documents, PDF text); the opt-in
          # enrichment layer uses tesseract (OCR) and whisper-cli (speech to
          # text). Put them all on PATH and point WHISPER_MODEL at the bundled
          # model, so the features work without extra setup.
          postFixup = ''
            wrapProgram $out/bin/tagbrowser \
              --prefix PATH : ${
                lib.makeBinPath [
                  pkgs.ffmpeg
                  pkgs.tesseract
                  pkgs.whisper-cpp
                  pkgs.pandoc
                  pkgs.poppler-utils
                ]
              } \
              --set WHISPER_MODEL ${whisperModel}
          '';

          doCheck = true;
          checkPhase = ''
            runHook preCheck
            ${pkgs.python3.interpreter} -m unittest discover -s tests
            runHook postCheck
          '';

          meta = {
            description = "TUI file browser that groups files by tag instead of folder";
            mainProgram = "tagbrowser";
            license = lib.licenses.mit;
            platforms = lib.platforms.linux;
          };
        };

      mkTagfiles =
        pkgs:
        let
          inherit (pkgs) lib;
          # The window is PySide6/Qt WebEngine; the server is pure stdlib.
          python = pkgs.python3.withPackages (ps: [ ps.pyside6 ]);
          tools = [
            pkgs.p7zip
            pkgs.imagemagick
            pkgs.ffmpeg
            pkgs.poppler-utils
            pkgs.glib
            pkgs.xdg-utils
            pkgs.coreutils
          ];
        in
        pkgs.runCommand "tagfiles-0.1.0"
          {
            nativeBuildInputs = [ pkgs.makeWrapper ];
            meta = {
              description = "Tag-first GUI file manager";
              mainProgram = "tagfiles";
              license = lib.licenses.mit;
              platforms = lib.platforms.linux;
            };
          }
          ''
            mkdir -p $out/share/tagfiles $out/share/icons/hicolor/scalable/apps $out/bin
            cp ${./tagfiles}/tagfiles.py $out/share/tagfiles/
            cp ${./tagfiles}/index.html $out/share/tagfiles/
            cp ${./tagfiles}/tagfiles.svg $out/share/tagfiles/
            cp ${./tagfiles}/tagfiles.svg $out/share/icons/hicolor/scalable/apps/tagfiles.svg

            # 7z/7za extracts archives, magick/ffmpeg/pdftoppm make thumbnails,
            # gio handles the trash. TAGFILES_WEB is where index.html lives.
            makeWrapper ${python}/bin/python3 $out/bin/tagfiles \
              --add-flags "-I $out/share/tagfiles/tagfiles.py" \
              --prefix PATH : ${lib.makeBinPath tools} \
              --set TAGFILES_WEB $out/share/tagfiles
          '';
    in
    {
      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          tagbrowser = mkTagbrowser pkgs;
          tagfiles = mkTagfiles pkgs;
          default = self.packages.${system}.tagbrowser;
        }
      );

      apps = forAllSystems (system: {
        tagbrowser = {
          type = "app";
          program = "${self.packages.${system}.tagbrowser}/bin/tagbrowser";
        };
        tagfiles = {
          type = "app";
          program = "${self.packages.${system}.tagfiles}/bin/tagfiles";
        };
        default = self.apps.${system}.tagbrowser;
      });

      checks = forAllSystems (system: {
        # The package's own checkPhase runs the unit tests.
        tagbrowser = self.packages.${system}.tagbrowser;
        # The tagfiles server is stdlib only, so its smoke test needs no Qt.
        tagfiles-serve =
          nixpkgs.legacyPackages.${system}.runCommand "tagfiles-serve-test"
            {
              nativeBuildInputs = [ nixpkgs.legacyPackages.${system}.python3 ];
            }
            ''
              python3 -m unittest discover -s ${./tagfiles}/tests -v
              touch $out
            '';
      });

      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          py = pkgs.python3Packages;
        in
        {
          default = pkgs.mkShell {
            packages = [
              pkgs.python3
              py.textual
              py.textual-image
              py.pillow
              py.httpx
              py.tomli-w
            ];
          };
        }
      );

      formatter = forAllSystems (system: nixpkgs.legacyPackages.${system}.nixfmt-rfc-style);
    };
}
