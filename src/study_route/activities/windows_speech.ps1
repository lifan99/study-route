# Use the installed Windows voices that also appear in Settings. Only dialogue arrives on stdin.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer,Windows.Media.SpeechSynthesis,ContentType=WindowsRuntime]
$streamType = [Windows.Media.SpeechSynthesis.SpeechSynthesisStream,Windows.Media.SpeechSynthesis,ContentType=WindowsRuntime]
$awaitMethod = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetGenericArguments().Count -eq 1 -and
    $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
$engine = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::new()
$clips = [System.Collections.Generic.List[string]]::new()
try {
    foreach ($line in ([Console]::In.ReadToEnd() | ConvertFrom-Json)) {
        $language = if ($line.text -match '[\u3400-\u9fff]') { 'zh' } else { 'en' }
        $voices = @([Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices |
            Where-Object { $_.Language.Split('-')[0] -eq $language } | Sort-Object Id)
        if ($voices.Count -lt 2) { throw 'Install two local voices for the dialogue language.' }
        $index = if ($line.speaker -eq 'host') { 0 } else { 1 }
        $engine.Voice = $voices[$index]
        $operation = $engine.SynthesizeTextToStreamAsync([string]$line.text)
        $task = $awaitMethod.MakeGenericMethod($streamType).Invoke($null, @($operation))
        $task.Wait()
        $speech = $task.Result
        $audio = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($speech.GetInputStreamAt(0))
        $buffer = [IO.MemoryStream]::new()
        try {
            $audio.CopyTo($buffer)
            $clips.Add([Convert]::ToBase64String($buffer.ToArray()))
        } finally {
            $audio.Dispose()
            $buffer.Dispose()
            $speech.Dispose()
        }
    }
    [Console]::Write((ConvertTo-Json -InputObject $clips.ToArray() -Compress))
} finally {
    $engine.Dispose()
}
