### Changed

- **`local-vm.py run` stops its throwaway copy at once.** After the results are collected, QEMU quits instead of waiting for Windows to shut down. The copy is deleted next, so a clean shutdown kept nothing and cost about 24 s of every run (measured on the Ryzen: 16.5 to 33.6 s across six runs), which a launcher pod spent holding its memory and CPU. Bases and guests stopped with `down` still shut down cleanly.
