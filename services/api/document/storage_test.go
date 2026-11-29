package document

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type zeroReader struct{}

func (zeroReader) Read(p []byte) (int, error) {
	clear(p)
	return len(p), nil
}

func assertDirEmpty(t *testing.T, dir string) {
	t.Helper()

	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("read dir: %v", err)
	}
	if len(entries) != 0 {
		t.Fatalf("dir %s is not empty: %v", dir, entries)
	}
}

func TestSaveUploadedFileTXT(t *testing.T) {
	dir := t.TempDir()
	content := "hello from txt"

	storagePath, mimeType, size, err := SaveUploadedFile(
		dir, "doc-1", "sample.txt", strings.NewReader(content),
	)
	if err != nil {
		t.Fatalf("SaveUploadedFile: %v", err)
	}

	if storagePath != "doc-1.txt" {
		t.Errorf("storagePath = %q, want doc-1.txt", storagePath)
	}
	if mimeType != "text/plain" {
		t.Errorf("mimeType = %q, want text/plain", mimeType)
	}
	if size != int64(len(content)) {
		t.Errorf("size = %d, want %d", size, len(content))
	}

	saved, err := os.ReadFile(filepath.Join(dir, storagePath))
	if err != nil {
		t.Fatalf("read saved file: %v", err)
	}
	if string(saved) != content {
		t.Errorf("saved content = %q, want %q", saved, content)
	}
}

func TestSaveUploadedFilePDF(t *testing.T) {
	dir := t.TempDir()
	content := "%PDF-1.4\nfake pdf body"

	storagePath, mimeType, size, err := SaveUploadedFile(
		dir, "doc-2", "sample.pdf", strings.NewReader(content),
	)
	if err != nil {
		t.Fatalf("SaveUploadedFile: %v", err)
	}

	if storagePath != "doc-2.pdf" {
		t.Errorf("storagePath = %q, want doc-2.pdf", storagePath)
	}
	if mimeType != "application/pdf" {
		t.Errorf("mimeType = %q, want application/pdf", mimeType)
	}
	if size != int64(len(content)) {
		t.Errorf("size = %d, want %d", size, len(content))
	}

	saved, err := os.ReadFile(filepath.Join(dir, storagePath))
	if err != nil {
		t.Fatalf("read saved file: %v", err)
	}
	if string(saved) != content {
		t.Errorf("saved content = %q, want %q", saved, content)
	}
}

func TestSaveUploadedFileInvalidPDF(t *testing.T) {
	dir := t.TempDir()

	_, _, _, err := SaveUploadedFile(
		dir, "doc-3", "sample.pdf", strings.NewReader("not a pdf"),
	)
	if !errors.Is(err, ErrInvalidPDF) {
		t.Fatalf("err = %v, want ErrInvalidPDF", err)
	}

	assertDirEmpty(t, dir)
}

func TestSaveUploadedFileUnsupportedType(t *testing.T) {
	dir := t.TempDir()

	_, _, _, err := SaveUploadedFile(
		dir, "doc-4", "sample.md", strings.NewReader("hello"),
	)
	if !errors.Is(err, ErrUnsupportedFileType) {
		t.Fatalf("err = %v, want ErrUnsupportedFileType", err)
	}
}

func TestSaveUploadedFileEmpty(t *testing.T) {
	dir := t.TempDir()

	_, _, _, err := SaveUploadedFile(
		dir, "doc-5", "empty.txt", strings.NewReader(""),
	)
	if !errors.Is(err, ErrEmptyFile) {
		t.Fatalf("err = %v, want ErrEmptyFile", err)
	}

	assertDirEmpty(t, dir)
}

func TestSaveUploadedFileTooLarge(t *testing.T) {
	dir := t.TempDir()

	_, _, _, err := SaveUploadedFile(
		dir,
		"doc-6",
		"big.txt",
		io.LimitReader(zeroReader{}, MaxUploadSize+1),
	)
	if !errors.Is(err, ErrFileTooLarge) {
		t.Fatalf("err = %v, want ErrFileTooLarge", err)
	}

	assertDirEmpty(t, dir)
}

func TestSaveUploadedFileUppercaseExtension(t *testing.T) {
	dir := t.TempDir()

	storagePath, mimeType, _, err := SaveUploadedFile(
		dir, "doc-7", "SAMPLE.PDF", strings.NewReader("%PDF-1.4\n"),
	)
	if err != nil {
		t.Fatalf("SaveUploadedFile: %v", err)
	}
	if storagePath != "doc-7.pdf" {
		t.Errorf("storagePath = %q, want doc-7.pdf", storagePath)
	}
	if mimeType != "application/pdf" {
		t.Errorf("mimeType = %q, want application/pdf", mimeType)
	}
}
