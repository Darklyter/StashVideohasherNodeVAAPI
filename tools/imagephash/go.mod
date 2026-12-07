module github.com/Darklyter/StashVideohasherNodeVAAPI/tools/imagephash

// Module versions follow Stash's go.mod. The toolchain must be the Go version the
// Stash release was built with (v0.32.0: go1.25.9, docker/compiler/Dockerfile):
// Go's JPEG decoder changed after 1.25, and a newer Go gives 2-bit different
// hashes for a few images. build.sh forces this toolchain.
go 1.25.0

toolchain go1.25.9

require (
	github.com/corona10/goimagehash v1.1.0
	golang.org/x/image v0.41.0
)

require github.com/nfnt/resize v0.0.0-20180221191011-83c6a9932646 // indirect
