// Package decode turns UTF-16 bytes into a string. It pins golang.org/x/text v0.3.0, whose
// UTF-16 decoder has a known vulnerability (GO-2020-0015): govulncheck must report it.
package decode

import "golang.org/x/text/encoding/unicode"

// UTF16 decodes little-endian UTF-16 with an optional BOM.
func UTF16(b []byte) (string, error) {
	dec := unicode.UTF16(unicode.LittleEndian, unicode.UseBOM).NewDecoder()
	return dec.String(string(b))
}
