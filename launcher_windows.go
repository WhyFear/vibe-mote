package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unicode/utf8"
	"unsafe"
)

const createNoWindow = 0x08000000

func isFile(path string) bool {
	info, err := os.Stat(path)
	return err == nil && info.Mode().IsRegular()
}

func pythonOverride(data []byte) string {
	line, _, _ := strings.Cut(string(data), "\n")
	if line != "" && !utf8.ValidString(line) {
		// The VBS launcher read python.txt using the system ANSI code page.
		buffer := make([]uint16, len(line))
		convert := syscall.NewLazyDLL("kernel32.dll").NewProc("MultiByteToWideChar")
		count, _, _ := convert.Call(0, 0, uintptr(unsafe.Pointer(unsafe.StringData(line))),
			uintptr(len(line)), uintptr(unsafe.Pointer(&buffer[0])), uintptr(len(buffer)))
		line = syscall.UTF16ToString(buffer[:count])
	}
	return strings.TrimSpace(strings.TrimPrefix(line, "\uFEFF"))
}

func findPython(dir string) (string, error) {
	if data, err := os.ReadFile(filepath.Join(dir, "python.txt")); err == nil {
		path := pythonOverride(data)
		if filepath.IsAbs(path) && isFile(path) {
			return path, nil
		}
	}
	venv := filepath.Join(dir, ".venv")
	venvWindowless := filepath.Join(venv, "Scripts", "pythonw.exe")
	if isFile(venvWindowless) && isFile(filepath.Join(venv, "pyvenv.cfg")) &&
		isFile(filepath.Join(venv, "Scripts", "python.exe")) {
		return venvWindowless, nil
	}
	if path := filepath.Join(dir, "runtime", "pythonw.exe"); isFile(path) {
		return path, nil
	}

	localPython := filepath.Join(os.Getenv("LOCALAPPDATA"), "Programs", "Python")
	for _, root := range []string{localPython, `C:\`} {
		if !filepath.IsAbs(root) {
			continue
		}
		for _, version := range []string{"313", "312", "311", "310"} {
			if path := filepath.Join(root, "Python"+version, "pythonw.exe"); isFile(path) {
				return path, nil
			}
		}
	}
	for _, root := range []string{localPython, `C:\`, `D:\DEV`} {
		if !filepath.IsAbs(root) {
			continue
		}
		entries, _ := os.ReadDir(root)
		for _, entry := range entries {
			if entry.IsDir() {
				for _, location := range []string{"", "Scripts"} {
					path := filepath.Join(root, entry.Name(), location, "pythonw.exe")
					if isFile(path) {
						return path, nil
					}
				}
			}
		}
	}
	if path, err := exec.LookPath("pythonw.exe"); err == nil {
		return path, nil
	}
	return "", fmt.Errorf("Python was not found. Extract the complete offline ZIP or install Python 3.10+ from python.org")
}

type startupMarker struct {
	contents string
	written  int64
}

func readyMarker(path string) startupMarker {
	data, err := os.ReadFile(path)
	if err != nil {
		return startupMarker{}
	}
	fields := strings.Fields(string(data))
	if len(fields) != 2 {
		return startupMarker{}
	}
	port, portErr := strconv.Atoi(fields[0])
	pid, pidErr := strconv.Atoi(fields[1])
	if portErr != nil || pidErr != nil || port < 1 || port > 65535 || pid < 1 {
		return startupMarker{}
	}
	info, err := os.Stat(path)
	if err != nil {
		return startupMarker{}
	}
	return startupMarker{string(data), info.ModTime().UnixNano()}
}

func launch(dir string, args []string) error {
	app := filepath.Join(dir, "app.py")
	if !isFile(app) {
		return fmt.Errorf("app.py is missing. Extract the complete ZIP and run VibeMote.exe from the extracted folder")
	}
	python, err := findPython(dir)
	if err != nil {
		return err
	}

	marker := filepath.Join(dir, "_ready.txt")
	before := readyMarker(marker)
	cmd := exec.Command(python, append([]string{app}, args...)...)
	cmd.Dir = dir
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: createNoWindow}
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("could not launch %s: %w", python, err)
	}

	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	tick := time.NewTicker(100 * time.Millisecond)
	defer tick.Stop()
	timeout := time.NewTimer(20 * time.Second)
	defer timeout.Stop()
	for {
		select {
		case err := <-done:
			return err // Opening the already-running console also exits successfully.
		case <-tick.C:
			if after := readyMarker(marker); after.contents != "" && after != before {
				return nil
			}
		case <-timeout.C:
			return fmt.Errorf("the management service did not become ready within 20 seconds")
		}
	}
}

func main() {
	args := os.Args[1:]
	silent := false
	for _, arg := range args {
		if arg == "--silent" || arg == "--boot" {
			silent = true
		}
	}
	self, err := os.Executable()
	dir := filepath.Dir(self)
	if err == nil {
		err = launch(dir, args)
	}
	if err == nil {
		return
	}
	if !silent {
		message := "VibeMote could not start.\n\n" + err.Error()
		log := filepath.Join(dir, "client.log")
		hasLog := isFile(log)
		if hasLog {
			message += "\n\nOpen client.log for startup details."
		}
		body, _ := syscall.UTF16PtrFromString(message)
		title, _ := syscall.UTF16PtrFromString("VibeMote")
		syscall.NewLazyDLL("user32.dll").NewProc("MessageBoxW").Call(
			0, uintptr(unsafe.Pointer(body)), uintptr(unsafe.Pointer(title)), 0x10)
		if hasLog {
			_ = exec.Command(filepath.Join(os.Getenv("SystemRoot"), "System32", "notepad.exe"), log).Start()
		}
	}
	os.Exit(1)
}
