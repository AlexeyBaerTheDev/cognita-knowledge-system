package document

import (
	"bufio"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
)

func SaveUploadedFile(
	dir string,
	docID string,
	originalName string,
	src io.Reader,
) (storagePath string, mimeType string, size int64, err error) {
	ext := strings.ToLower(filepath.Ext(filepath.Base(originalName)))

	switch ext {
	case ".pdf":
		mimeType = "application/pdf"
	case ".txt":
		mimeType = "text/plain"
	default:
		return "", "", 0, ErrUnsupportedFileType
	}

	if dir == "" {
		return "", "", 0, fmt.Errorf("upload dir is empty")
	}

	storedName := docID + ext

	if err := os.MkdirAll(dir, 0o755); err != nil {
		return "", "", 0, fmt.Errorf("create upload dir %s: %w", dir, err)
	}

	tmp, err := os.CreateTemp(dir, ".upload-*")
	if err != nil {
		return "", "", 0, fmt.Errorf("create temp file: %w", err)
	}
	tmpName := tmp.Name()

	committed := false
	defer func() {
		if !committed {
			_ = tmp.Close()
			_ = os.Remove(tmpName)
		}
	}()

	br := bufio.NewReader(src)

	if ext == ".pdf" {
		head, err := br.Peek(5)
		if err != nil || string(head) != "%PDF-" {
			return "", "", 0, ErrInvalidPDF
		}
	}

	n, err := io.Copy(tmp, io.LimitReader(br, MaxUploadSize+1))
	if err != nil {
		return "", "", 0, fmt.Errorf("copy file: %w", err)
	}

	if n > MaxUploadSize {
		return "", "", 0, ErrFileTooLarge
	}
	if n == 0 {
		return "", "", 0, ErrEmptyFile
	}

	if err := tmp.Sync(); err != nil {
		return "", "", 0, fmt.Errorf("sync temp file: %w", err)
	}
	if err := tmp.Chmod(0o644); err != nil {
		return "", "", 0, fmt.Errorf("chmod temp file: %w", err)
	}
	if err := tmp.Close(); err != nil {
		return "", "", 0, fmt.Errorf("close temp file: %w", err)
	}

	if err := os.Rename(tmpName, filepath.Join(dir, storedName)); err != nil {
		return "", "", 0, fmt.Errorf("rename file: %w", err)
	}

	committed = true

	return storedName, mimeType, n, nil
}
