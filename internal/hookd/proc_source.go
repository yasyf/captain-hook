package hookd

import (
	"path/filepath"
	"slices"
	"strings"
)

type procRow struct {
	PID       int
	PPID      int
	PGID      int
	StartUnix int64
	StartUsec int32
	Comm      string
}

type procIdentity struct {
	PID       int
	StartUnix int64
	StartUsec int32
}

func (r procRow) identity() procIdentity {
	return procIdentity{PID: r.PID, StartUnix: r.StartUnix, StartUsec: r.StartUsec}
}

type procUsage struct {
	CPUSeconds  float64
	DiskBytes   uint64
	MemoryBytes uint64
	CPUKnown    bool
	DiskKnown   bool
	MemoryKnown bool
}

type procSource interface {
	snapshot() (map[int]procRow, error)
	probe(pid int) (procRow, bool)
	usage(pid int) (procUsage, bool)
	argv(pid int) ([]string, bool)
	cwd(pid int) (string, bool)
}

var scriptRuntimes = map[string]bool{"node": true, "bun": true, "deno": true}

func isClaudeCLIJS(token string) bool {
	return filepath.Base(token) == "cli.js" && strings.Contains(filepath.Dir(token), "claude")
}

func isClaudeArgv(argv []string) bool {
	if len(argv) == 0 || slices.Contains(argv[1:], "--bg-pty-host") {
		return false
	}
	if strings.HasSuffix(filepath.Dir(argv[0]), "/claude/versions") {
		return true
	}
	base := filepath.Base(argv[0])
	name, title, _ := strings.Cut(base, " ")
	switch {
	case name == "claude":
		return title != "bg-pty-host" && (len(argv) < 2 || argv[1] != "bg-pty-host")
	case scriptRuntimes[base]:
		for _, arg := range argv[1:] {
			if isClaudeCLIJS(arg) {
				return true
			}
		}
	}
	return false
}

func isPiEntry(token string) bool {
	base := filepath.Base(token)
	if base == "pi" && (strings.Contains(token, "/") || strings.Contains(token, `\`)) {
		return true
	}
	return (base == "cli.js" || base == "rpc-entry.js") && strings.Contains(filepath.Dir(token), "pi-coding-agent")
}

func isPiArgv(argv []string) bool {
	if len(argv) == 0 {
		return false
	}
	base := filepath.Base(argv[0])
	name, _, _ := strings.Cut(base, " ")
	switch {
	case name == "pi":
		return true
	case scriptRuntimes[base]:
		for _, arg := range argv[1:] {
			if arg == "--" {
				break
			}
			if isPiEntry(arg) {
				return true
			}
		}
	}
	return false
}

func isAgentArgv(argv []string) bool {
	if isClaudeArgv(argv) || isPiArgv(argv) {
		return true
	}
	if len(argv) == 0 {
		return false
	}
	name, _, _ := strings.Cut(filepath.Base(argv[0]), " ")
	return name == "claude" || name == "codex" || name == "pi"
}

func childIndex(table map[int]procRow) map[int][]int {
	children := make(map[int][]int, len(table))
	for pid, row := range table {
		children[row.PPID] = append(children[row.PPID], pid)
	}
	return children
}
