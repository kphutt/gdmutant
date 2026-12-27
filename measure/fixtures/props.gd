class_name Props
extends RefCounted

signal moved(value: int)

var writes := 0
var moves: Array = []

var level: int = 1:
	set(value):
		if value < 0:
			writes += 1
			return
		level = value
		moved.emit(value)
	get:
		return level

var doubled := 2:
	get:
		if doubled > 50:
			return 100
		return doubled * 2

var free_form:
	set(value):
		writes += 1
		free_form = value
	get:
		return free_form

var label: String:
	get: return "L" + str(writes)
	set(value): writes += 10

var branchy: int:
	get:
		if writes > 3:
			return 1
		else:
			return 0

var routed: int = 0:
	set = _set_routed, get = _get_routed

var cached: Array[int] = []:
	get:
		if cached.is_empty():
			cached.append(4)
		return cached

var guarded_flag := false:
	set(value):
		if !value && guarded_flag:
			writes += 100
		guarded_flag = value

static var shared: int = 0:
	set(value):
		shared = value + 1
		print("shared")


class Inner:
	var power: float = 1.0:
		set(value):
			var clip := func(v: float) -> float: return minf(v, 9.0)
			power = clip.call(value)


func _set_routed(value: int) -> void:
	routed = value + 1


func _get_routed() -> int:
	return routed


func watch() -> void:
	moved.connect(_on_moved)


func _on_moved(value: int) -> void:
	moves.append(value)
