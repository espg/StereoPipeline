/* Minimal replacement for libicudata: a valid, empty ICU common-data
 * package. ICU then has no converter aliases, locales, collation or
 * break-iteration data, but the algorithmic converters (UTF-8, UTF-16,
 * ISO-8859-1, US-ASCII) still work, which is all Xerces-C needs to parse
 * UTF-8 XML. Build (ICU major version 78 shown):
 *   gcc -shared -fPIC -DICU_MAJOR=78 -Wl,-soname,libicudata.so.78 \
 *       -o libicudata.so.78 icudata_stub.c
 * See ICU's udata.cpp (udata_checkCommonData, CmnD format version 1). */
#include <stdint.h>

#ifndef ICU_MAJOR
#error define ICU_MAJOR
#endif
#define CAT_(a, b) a##b
#define CAT(a, b) CAT_(a, b)
#define SYM CAT(CAT(icudt, ICU_MAJOR), _dat)

struct icu_common_data {
  /* MappedData */
  uint16_t headerSize;
  uint8_t  magic1, magic2;
  /* UDataInfo */
  uint16_t size;
  uint16_t reservedWord;
  uint8_t  isBigEndian, charsetFamily, sizeofUChar, reservedByte;
  uint8_t  dataFormat[4];
  uint8_t  formatVersion[4];
  uint8_t  dataVersion[4];
  uint8_t  pad[8];          /* header padded to 32 bytes */
  /* Table of contents, format version 1: entry count, then entries */
  uint32_t count;
  uint32_t pad2[3];
};

__attribute__((visibility("default"), aligned(16)))
const struct icu_common_data SYM = {
  32, 0xda, 0x27,
  20, 0, 0 /* little endian */, 0 /* ASCII family */, 2, 0,
  {'C', 'm', 'n', 'D'}, {1, 0, 0, 0}, {0, 0, 0, 0},
  {0},
  0, {0, 0, 0}
};
