package document

import (
	"bytes"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"testing"
)

func uploadRequest(t *testing.T, filename string, content []byte) *http.Request {
	t.Helper()

	var body bytes.Buffer
	writer := multipart.NewWriter(&body)

	if filename != "" {
		part, err := writer.CreateFormFile("file", filename)
		if err != nil {
			t.Fatalf("create form file: %v", err)
		}
		if _, err := part.Write(content); err != nil {
			t.Fatalf("write form file: %v", err)
		}
	}

	if err := writer.Close(); err != nil {
		t.Fatalf("close multipart writer: %v", err)
	}

	req := httptest.NewRequest(
		http.MethodPost,
		"/api/v1/documents/upload",
		&body,
	)
	req.Header.Set("Content-Type", writer.FormDataContentType())
	return req
}

func TestUploadHandlerMissingFile(t *testing.T) {
	svc := &Service{uploadDir: t.TempDir()}
	rec := httptest.NewRecorder()

	UploadHandler(svc).ServeHTTP(rec, uploadRequest(t, "", nil))

	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want %d", rec.Code, http.StatusBadRequest)
	}
}

func TestUploadHandlerUnsupportedType(t *testing.T) {
	svc := &Service{uploadDir: t.TempDir()}
	rec := httptest.NewRecorder()

	UploadHandler(svc).ServeHTTP(rec, uploadRequest(t, "note.md", []byte("hello")))

	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want %d", rec.Code, http.StatusBadRequest)
	}
}

func TestUploadHandlerInvalidPDF(t *testing.T) {
	svc := &Service{uploadDir: t.TempDir()}
	rec := httptest.NewRecorder()

	UploadHandler(svc).ServeHTTP(rec, uploadRequest(t, "bad.pdf", []byte("not a pdf")))

	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want %d", rec.Code, http.StatusBadRequest)
	}
}

func TestUploadHandlerEmptyFile(t *testing.T) {
	svc := &Service{uploadDir: t.TempDir()}
	rec := httptest.NewRecorder()

	UploadHandler(svc).ServeHTTP(rec, uploadRequest(t, "empty.txt", nil))

	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want %d", rec.Code, http.StatusBadRequest)
	}
}
