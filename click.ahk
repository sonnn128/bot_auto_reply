#Requires AutoHotkey v2.0
CoordMode "Mouse", "Screen"
x := 0, y := 0
on := false

F6:: {                      ; lấy vị trí chuột hiện tại
    global x, y
    MouseGetPos &x, &y
}

F7:: {                      ; bật/tắt auto click
    global on := !on
    SetTimer DoClick, on ? 100 : 0   ; 100 = mỗi 0.1s
}

DoClick() {
    Click x, y
}