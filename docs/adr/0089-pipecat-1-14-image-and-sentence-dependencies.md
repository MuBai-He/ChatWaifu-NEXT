# ADR 0089. Pipecat 1.14 and Pillow 13 for the Runtime

Accepted for the dependency security update on 2026-11-30.

The Runtime pins Pipecat 1.14.0 and uses Pillow 13. Pipecat 1.7.0 limits Pillow to versions below 13, while the image-library advisories in the existing dependency audit require 13. The updated wheel supports the current WebRTC adapter and bundles sentence segmentation through sentencex.

Source launchers and packaged sidecars load the installed sentence rules. Bootstrap and installer paths no longer download or package the old Punkt tables. Existing state directories can retain those files for older releases. The Silero VAD asset, audio/transport interfaces and active-generation cancellation rules continue to be verified through their existing checks.

This change is released through the normal locked Python environment. Rolling back requires the previous lock and sidecar together.
