ObjC.import('Cocoa');
ObjC.import('Foundation');

// Downloads the official Python installer and installs it when no usable
// Python 3 with Tkinter is available. Shows a small native progress window.
function run(argv) {
    var url = argv[0] || '';
    var dest = argv[1] || '';
    var mode = argv[2] || 'install';
    if (!url || !dest) throw new Error('Uso: install_python_macos.js <url> <destino> [install|download]');

    var fm = $.NSFileManager.defaultManager;
    var app = $.NSApplication.sharedApplication;
    app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
    app.activateIgnoringOtherApps(true);

    function pump(sec) {
        $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(sec));
    }
    function makeTask(path, args) {
        var task = $.NSTask.alloc.init;
        task.setLaunchPath(path);
        task.setArguments(args);
        return task;
    }
    function fileSize(path) {
        var attrs = fm.attributesOfItemAtPathError(path, null);
        if (!attrs || typeof attrs.objectForKey !== 'function') return 0;
        var num = attrs.objectForKey($.NSFileSize);
        return num ? num.doubleValue : 0;
    }
    function headerSize(target) {
        var task = makeTask('/usr/bin/curl', ['-fsIL', '--max-time', '25', target]);
        var pipe = $.NSPipe.pipe;
        task.setStandardOutput(pipe);
        task.setStandardError($.NSFileHandle.fileHandleWithNullDevice);
        task.launch;
        task.waitUntilExit;
        if (task.terminationStatus !== 0) return 0;
        var data = pipe.fileHandleForReading.readDataToEndOfFile;
        var text = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding).js;
        var total = 0;
        var lines = text.split(/\r?\n/);
        for (var i = 0; i < lines.length; i++) {
            var m = /^\s*content-length:\s*(\d+)/i.exec(lines[i]);
            if (m) total = parseInt(m[1], 10);
        }
        return total;
    }

    var win = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
        $.NSMakeRect(0, 0, 400, 132),
        $.NSWindowStyleMaskTitled,
        $.NSBackingStoreBuffered, false);
    win.setTitle('Python');
    win.setReleasedWhenClosed(false);
    win.center;
    win.setLevel($.NSFloatingWindowLevel);

    var content = win.contentView;
    var label = $.NSTextField.alloc.initWithFrame($.NSMakeRect(20, 76, 360, 26));
    label.setStringValue('Downloading python...');
    label.setBezeled(false);
    label.setDrawsBackground(false);
    label.setEditable(false);
    label.setSelectable(false);
    label.setFont($.NSFont.systemFontOfSize(15));
    label.setAlignment($.NSTextAlignmentCenter);
    content.addSubview(label);

    var bar = $.NSProgressIndicator.alloc.initWithFrame($.NSMakeRect(28, 42, 344, 20));
    bar.setStyle($.NSProgressIndicatorBarStyle);
    bar.setIndeterminate(false);
    bar.setMinValue(0);
    bar.setMaxValue(100);
    bar.setDoubleValue(0);
    bar.setUsesThreadedAnimation(true);
    bar.setDisplayedWhenStopped(true);
    content.addSubview(bar);

    win.makeKeyAndOrderFront(null);
    win.orderFrontRegardless;
    app.activateIgnoringOtherApps(true);
    pump(0.15);

    try {
        if (fm.fileExistsAtPath(dest)) fm.removeItemAtPathError(dest, null);
        var total = headerSize(url);
        if (total <= 0) {
            bar.setIndeterminate(true);
            bar.startAnimation(null);
        }

        var errPipe = $.NSPipe.pipe;
        var dl = makeTask('/usr/bin/curl', ['-fL', '--silent', '--show-error', '--retry', '2', '--connect-timeout', '20', '-o', dest, url]);
        dl.setStandardOutput($.NSFileHandle.fileHandleWithNullDevice);
        dl.setStandardError(errPipe);
        dl.launch;

        while (dl.isRunning) {
            if (total > 0) {
                var pct = Math.min(99, Math.floor((fileSize(dest) * 100) / total));
                bar.setDoubleValue(pct);
            }
            pump(0.08);
        }
        dl.waitUntilExit;

        var status = Number(dl.terminationStatus);
        var errText = '';
        try {
            errText = $.NSString.alloc.initWithDataEncoding(errPipe.fileHandleForReading.readDataToEndOfFile, $.NSUTF8StringEncoding).js;
        } catch (e) {}
        var actual = fileSize(dest);
        if (status !== 0 || actual <= 0 || (total > 0 && actual !== total)) {
            throw new Error('No se pudo descargar Python' + (errText && errText.trim() ? ': ' + errText.trim() : ''));
        }

        bar.setDoubleValue(100);
        if (mode === 'download') {
            pump(0.15);
            win.orderOut(null);
            win.close;
            return 0;
        }

        label.setStringValue('Installing python...');
        bar.setIndeterminate(true);
        bar.startAnimation(null);
        win.setLevel($.NSNormalWindowLevel);
        pump(0.2);

        var installer = Application.currentApplication();
        installer.includeStandardAdditions = true;
        var quote = function (p) { return "'" + String(p).replace(/'/g, "'\\''") + "'"; };
        var cmd = '/usr/sbin/installer -pkg ' + quote(dest) + ' -target /';
        installer.doShellScript(cmd, { administratorPrivileges: true });

        win.orderOut(null);
        win.close;
        return 0;
    } catch (err) {
        try { win.orderOut(null); win.close; } catch (e) {}
        throw err;
    }
}
