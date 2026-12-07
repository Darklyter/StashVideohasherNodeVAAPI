// imagephash: Stash's image phash, computed by the same Go code Stash uses.
//
// Stash (pkg/hash/imagephash) decodes an image with Go's image.Decode (JPEG,
// PNG, GIF and WebP registered) and hashes it with goimagehash.PerceptionHash.
// This program does exactly that, with the module versions Stash pins in its
// go.mod, so its hashes match Stash's bit for bit. The node's Python code uses
// it when image_phash_backend = "go".
//
// Usage:
//
//	imagephash FILE...   print "<hash>  <file>" for each file (for checking by hand)
//	imagephash -version  print the version and exit
//	imagephash -serve    answer requests on stdin/stdout (used by the node)
//
// -serve protocol, one request at a time: the node writes a 4-byte big-endian
// length followed by that many bytes of an encoded image; the helper answers
// with one line:
//
//	OK <16 hex digits>   the phash
//	FORMAT <message>     not a format Go decodes (Stash would try ffmpeg)
//	ERR <message>        the image could not be decoded or hashed
//
// The helper exits when stdin is closed.
package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"errors"
	"flag"
	"fmt"
	"image"
	"io"
	"os"
	"runtime"
	"runtime/debug"
	"strings"

	_ "image/gif"
	_ "image/jpeg"
	_ "image/png"

	"github.com/corona10/goimagehash"
	_ "golang.org/x/image/webp"
)

// Version is bumped when the protocol or the hashing changes.
const Version = "1.0.0"

// Images over this many bytes of decoded pixels hand their memory back to the
// OS straight away, so an idle worker does not sit on a 100 MP image's buffers.
const releaseAfterBytes = 64 << 20

// Requests larger than this are refused (a broken pipe, not an image).
const maxRequest = 2 << 30

func phash(data []byte) (hash uint64, pixels int, err error) {
	defer func() {
		if r := recover(); r != nil {
			err = fmt.Errorf("panic: %v", r)
		}
	}()
	img, _, err := image.Decode(bytes.NewReader(data))
	if err != nil {
		return 0, 0, err
	}
	b := img.Bounds()
	h, err := goimagehash.PerceptionHash(img)
	if err != nil {
		return 0, 0, err
	}
	return h.GetHash(), b.Dx() * b.Dy(), nil
}

func oneLine(err error) string {
	return strings.NewReplacer("\r", " ", "\n", " ").Replace(err.Error())
}

func serve() error {
	in := bufio.NewReaderSize(os.Stdin, 1<<20)
	out := bufio.NewWriter(os.Stdout)
	var size [4]byte
	for {
		if _, err := io.ReadFull(in, size[:]); err != nil {
			if errors.Is(err, io.EOF) {
				return nil
			}
			return err
		}
		n := binary.BigEndian.Uint32(size[:])
		if n > maxRequest {
			return fmt.Errorf("request of %d bytes is too large", n)
		}
		data := make([]byte, n)
		if _, err := io.ReadFull(in, data); err != nil {
			return err
		}
		hash, pixels, err := phash(data)
		data = nil
		switch {
		case errors.Is(err, image.ErrFormat):
			fmt.Fprintf(out, "FORMAT %s\n", oneLine(err))
		case err != nil:
			fmt.Fprintf(out, "ERR %s\n", oneLine(err))
		default:
			fmt.Fprintf(out, "OK %016x\n", hash)
		}
		if err := out.Flush(); err != nil {
			return err
		}
		if pixels*4 > releaseAfterBytes {
			debug.FreeOSMemory()
		}
	}
}

func main() {
	version := flag.Bool("version", false, "print the version and exit")
	serveMode := flag.Bool("serve", false, "answer length-prefixed requests on stdin")
	flag.Parse()

	switch {
	case *version:
		fmt.Printf("imagephash %s (%s, goimagehash v1.1.0)\n", Version, runtime.Version())
	case *serveMode:
		if err := serve(); err != nil {
			fmt.Fprintln(os.Stderr, "imagephash:", err)
			os.Exit(1)
		}
	case flag.NArg() > 0:
		failed := false
		for _, path := range flag.Args() {
			data, err := os.ReadFile(path)
			if err == nil {
				var hash uint64
				hash, _, err = phash(data)
				if err == nil {
					fmt.Printf("%016x  %s\n", hash, path)
					continue
				}
			}
			fmt.Fprintf(os.Stderr, "%s: %v\n", path, err)
			failed = true
		}
		if failed {
			os.Exit(1)
		}
	default:
		flag.Usage()
		os.Exit(2)
	}
}
