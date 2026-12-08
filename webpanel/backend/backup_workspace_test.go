package main

import (
	"bytes"
	"mime/multipart"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestBackupWorkspaceOrphanCleanup(t *testing.T) {
	root:=filepath.Join(t.TempDir(),"private")
	active,err:=newBackupWorkspace(root,".raw-export-")
	if err!=nil { t.Fatal(err) }
	defer active.cleanup()
	orphan,err:=newBackupWorkspace(root,".import-work-")
	if err!=nil { t.Fatal(err) }
	if err:=orphan.lock.Close();err!=nil { t.Fatal(err) }
	old:=time.Now().Add(-time.Hour)
	for _,dir:=range []string{active.dir,orphan.dir} {
		if err:=os.WriteFile(filepath.Join(dir,"private"),[]byte("secret"),0600);err!=nil { t.Fatal(err) }
		if err:=os.Chtimes(dir,old,old);err!=nil { t.Fatal(err) }
	}
	legacy:=filepath.Join(root,".raw-export-old")
	if err:=os.Mkdir(legacy,0700);err!=nil { t.Fatal(err) }
	os.Chtimes(legacy,old,old)
	archive:=filepath.Join(root,"old.tar.gz")
	os.WriteFile(archive,[]byte("legacy"),0600)
	n,err:=cleanBackupWorkspaces(root,time.Now().Add(-10*time.Minute))
	if err!=nil || n!=1 { t.Fatalf("cleanup count=%d err=%v",n,err) }
	for _,path:=range []string{active.dir,legacy,archive} {
		if _,err:=os.Stat(path);err!=nil { t.Fatal("removed protected path",err) }
	}
	if _,err:=os.Stat(orphan.dir);!os.IsNotExist(err) { t.Fatal("orphan remains",err) }
}

func TestBackupStreamingMultipart(t *testing.T) {
	var body bytes.Buffer
	w:=multipart.NewWriter(&body)
	part,err:=w.CreateFormFile("backup","test.tar.gz.enc")
	if err!=nil { t.Fatal(err) }
	part.Write([]byte("encrypted payload"))
	w.WriteField("backup_password","example-password")
	w.Close()
	r:=httptest.NewRequest("POST","/backup",&body)
	r.Header.Set("Content-Type",w.FormDataContentType())
	path:=filepath.Join(t.TempDir(),"archive")
	name,fields,err:=receiveBackupMultipart(r,path)
	if err!=nil || name!="test.tar.gz.enc" || fields["backup_password"]!="example-password" { t.Fatal(name,err) }
	data,err:=os.ReadFile(path)
	if err!=nil || string(data)!="encrypted payload" { t.Fatal("payload mismatch",err) }
}
