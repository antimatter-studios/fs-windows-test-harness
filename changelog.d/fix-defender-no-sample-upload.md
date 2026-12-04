### Security

- **The runner guest no longer sends our scripts and samples to Microsoft.** `runner-tools` sets Defender's cloud reporting off (`MAPSReporting 0`) and sample submission to never (`SubmitSamplesConsent 2`), which holds under tamper protection on the Windows 11 IoT Enterprise LTSC 2024 guest. Refresh an existing runner base with `local-vm.py runner-tools` and republish it.
