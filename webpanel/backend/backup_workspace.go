package main

import (
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

type backupWorkspace struct {
	dir string
	lock *os.File
}

func privateBackupDir(path string) bool {
	info, err := os.Lstat(path)
	if err != nil || !info.IsDir() || info.Mode().Perm() != 0700 { return false }
	stat, ok := info.Sys().(*syscall.Stat_t)
	return ok && stat.Uid == uint32(os.Geteuid())
}

func newBackupWorkspace(root, prefix string) (*backupWorkspace, error) {
	if err := os.MkdirAll(root, 0700); err != nil { return nil, err }
	if !privateBackupDir(root) { return nil, errors.New("unsafe backup workspace root") }
	dir, err := os.MkdirTemp(root, prefix)
	if err != nil { return nil, err }
	lock, err := os.OpenFile(filepath.Join(dir, ".lock"), os.O_CREATE|os.O_EXCL|os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil { os.RemoveAll(dir); return nil, err }
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX); err != nil { lock.Close(); os.RemoveAll(dir); return nil, err }
	return &backupWorkspace{dir,lock}, nil
}

func (w *backupWorkspace) cleanup() error {
	// Remove while locked. Do not explicitly unlock the shared descriptor:
	// an orphaned child may still own its inherited copy after parent death.
	err := os.RemoveAll(w.dir)
	return errors.Join(err,w.lock.Close())
}

func cleanBackupWorkspaces(root string, cutoff time.Time) (int,error) {
	if !privateBackupDir(root) { return 0, errors.New("unsafe or missing backup workspace root") }
	entries,err := os.ReadDir(root)
	if err != nil { return 0,err }
	count := 0
	for _,e := range entries {
		name := e.Name()
		if !strings.HasPrefix(name,".raw-export-") && !strings.HasPrefix(name,".import-work-") && !strings.HasPrefix(name,".wrapper-work-") { continue }
		dir := filepath.Join(root,name)
		if !privateBackupDir(dir) { continue }
		info,err := e.Info()
		if err != nil || !info.ModTime().Before(cutoff) { continue }
		// Never delete an unmarked legacy directory. A process from an older
		// release may still be using it. Report/migrate legacy files manually.
		lock,err := os.OpenFile(filepath.Join(dir,".lock"),os.O_RDWR|syscall.O_NOFOLLOW|syscall.O_NONBLOCK,0)
		if err != nil { continue }
		st,err := lock.Stat()
		if err != nil || !st.Mode().IsRegular() || st.Mode().Perm()!=0600 { lock.Close(); continue }
		owner,ok := st.Sys().(*syscall.Stat_t)
		if !ok || owner.Uid!=uint32(os.Geteuid()) { lock.Close(); continue }
		if syscall.Flock(int(lock.Fd()),syscall.LOCK_EX|syscall.LOCK_NB)!=nil { lock.Close(); continue }
		if err := os.RemoveAll(dir); err != nil { lock.Close(); return count,err }
		lock.Close()
		count++
	}
	return count,nil
}

func startBackupWorkspaceCleanup() {
	if err := os.MkdirAll(backupV2Root,0700); err != nil { log.Printf("Backup workspace init: %v",err); return }
	run := func(){
		n,err := cleanBackupWorkspaces(backupV2Root,time.Now().Add(-10*time.Minute))
		if err != nil { log.Printf("Backup workspace cleanup: %v",err) } else if n>0 { log.Printf("Removed %d abandoned backup workspaces",n) }
	}
	run()
	go func(){ ticker:=time.NewTicker(10*time.Minute); defer ticker.Stop(); for range ticker.C { run() } }()
}

// One bounded streaming upload; form fields may appear before or after it.
func receiveBackupMultipart(r *http.Request,path string) (string,map[string]string,error) {
	reader,err := r.MultipartReader()
	if err != nil { return "",nil,err }
	fields:=map[string]string{}
	name:=""
	for {
		part,err := reader.NextPart()
		if err==io.EOF { break }
		if err!=nil { return "",nil,err }
		key:=part.FormName()
		switch key {
		case "backup":
			if name!="" || part.FileName()=="" { part.Close(); return "",nil,errors.New("expected exactly one archive") }
			name=part.FileName()
			f,err:=os.OpenFile(path,os.O_CREATE|os.O_EXCL|os.O_WRONLY,0600)
			if err!=nil { part.Close(); return "",nil,err }
			n,err:=io.Copy(f,part)
			err=errors.Join(err,f.Close())
			if err!=nil || n==0 { part.Close(); return "",nil,fmt.Errorf("invalid archive: %v",err) }
		case "backup_password","allow_legacy_raw":
			if _,exists:=fields[key];exists { part.Close(); return "",nil,errors.New("duplicate field") }
			data,err:=io.ReadAll(io.LimitReader(part,4097))
			if err!=nil || len(data)>4096 { part.Close(); return "",nil,errors.New("invalid field") }
			fields[key]=string(data)
		default:
			// Unknown fields are bounded by MaxBytesReader on the caller.
		}
		if err:=part.Close();err!=nil { return "",nil,err }
	}
	if name=="" { return "",nil,errors.New("missing archive") }
	return name,fields,nil
}
