### Fixed

- **A guest's writes of zeros no longer reach the host disk.** The run disk
  takes `detect-zeroes=unmap`, so a range Windows fills with zeros, such as a
  fixed VHD it allocates or a mostly empty disk image it copies, is stored as
  zero clusters in the overlay instead of as data. It still reads as zeros.
