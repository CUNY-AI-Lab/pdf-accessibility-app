# Set Adobe Acrobat Reader up on a CI test machine so NVDA can read a tagged
# PDF in it unattended. Run once after installing Reader, before it first
# starts. Keys are from Adobe's Preference Reference (Enterprise Toolkit,
# FeatureLockDown and Privileged pages). They are written for both the
# 64-bit unified app and the 32-bit Reader; the one not installed ignores them.
#
# Reading preferences stay at Reader's defaults: "Override the reading order
# in tagged documents" is off, so Reader follows the tags, and small
# documents are delivered to the screen reader whole.

$ErrorActionPreference = "Stop"

function Set-Dword($path, $name, $value) {
  New-Item -Path $path -Force | Out-Null
  New-ItemProperty -Path $path -Name $name -Value $value -PropertyType DWord -Force | Out-Null
}

foreach ($root in @(
    "HKLM:\SOFTWARE\Policies\Adobe\Adobe Acrobat\DC",
    "HKLM:\SOFTWARE\WOW6432Node\Policies\Adobe\Adobe Acrobat\DC",
    "HKLM:\SOFTWARE\Policies\Adobe\Acrobat Reader\DC",
    "HKLM:\SOFTWARE\WOW6432Node\Policies\Adobe\Acrobat Reader\DC"
  )) {
  $lock = "$root\FeatureLockDown"
  # Protected Mode, Reader's sandbox, off: NVDA reads Reader's document
  # through a helper it loads into Reader's process.
  Set-Dword $lock "bProtectedMode" 0
  # Classic UI (AV1): avoids New Acrobat's untitled overlay windows and AI
  # side panes, and uses Reader's standard Win32 document view for NVDA.
  Set-Dword $lock "bEnableAV2Enterprise" 0
  # Keep the 64-bit unified app in free Reader mode without sign-in prompts.
  Set-Dword $lock "bIsSCReducedModeEnforcedEx" 1
  # No first-run tour, What's New screen, AI Assistant, "Try new Acrobat"
  # prompts, in-product messages or upgrade messages.
  Set-Dword $lock "bToggleFTE" 1
  Set-Dword $lock "bWhatsNewExp" 1
  Set-Dword $lock "bTryNewExp" 1
  Set-Dword $lock "bAcroSuppressUpsell" 1
  Set-Dword $lock "bEnableGentech" 0
  Set-Dword "$lock\cIPM" "bShowMsgAtLaunch" 0
  # Lock the default PDF handler.
  Set-Dword $lock "bDisablePDFHandlerSwitching" 1
  # No online services, Document Cloud, updates or notifications.
  Set-Dword "$lock\cServices" "bUpdater" 0
  Set-Dword "$lock\cServices" "bToggleNotifications" 1
  Set-Dword "$lock\cServices" "bToggleAdobeDocumentServices" 1
}

foreach ($userRoot in @(
    "HKCU:\SOFTWARE\Adobe\Adobe Acrobat\DC",
    "HKCU:\SOFTWARE\Adobe\Acrobat Reader\DC"
  )) {
  # User-level fallback for Protected Mode, Classic UI (AV1) and IPM prompts.
  Set-Dword "$userRoot\Privileged" "bProtectedMode" 0
  Set-Dword "$userRoot\AVGeneral" "bEnableAV2" 0
  Set-Dword "$userRoot\IPM" "bShowMsgAtLaunch" 0
  # Reader opens its Accessibility Setup Assistant the first time it runs with
  # a screen reader. Marking it as already run keeps Reader's defaults.
  Set-Dword "$userRoot\Accessibility" "iWizardRun" 1
  # Do not ask to become the default PDF application (key from Adobe's
  # community forum).
  foreach ($name in "iAppDoNotTakePDFOwnershipAtLaunch", "iAppDoNotTakePDFOwnershipAtLaunchWin10") {
    Set-Dword "$userRoot\AVAlert\cCheckbox" $name 1
  }
}

$exe = Get-ChildItem "C:\Program Files\Adobe", "C:\Program Files (x86)\Adobe" -Recurse -Include Acrobat.exe, AcroRd32.exe -ErrorAction SilentlyContinue |
  Where-Object { $_.FullName -notmatch '\\x86\\' } |
  Select-Object -First 1
if ($exe) {
  "{0} {1}" -f $exe.FullName, $exe.VersionInfo.ProductVersion
  # First document open in Classic UI shows a one-time "Try the new Acrobat
  # Reader" coachmark and initializes caches. Opening and closing one PDF here
  # clears it before NVDA reads the test suite.
  $warmupPdf = Get-ChildItem "../out/reference_suite/*.tagged.pdf" -ErrorAction SilentlyContinue |
    Select-Object -First 1
  if ($warmupPdf) {
    Start-Process -FilePath $exe.FullName -ArgumentList $warmupPdf.FullName | Out-Null
  } else {
    Start-Process -FilePath $exe.FullName | Out-Null
  }
  $deadline = (Get-Date).AddSeconds(30)
  while ((Get-Date) -lt $deadline) {
    $win = Get-Process -Name Acrobat, AcroRd32 -ErrorAction SilentlyContinue |
      Where-Object { $_.MainWindowHandle -ne 0 }
    if ($win) { break }
    Start-Sleep -Seconds 1
  }
  Start-Sleep -Seconds 10
  Get-Process -Name Acrobat, AcroRd32 -ErrorAction SilentlyContinue | ForEach-Object {
    [void]$_.CloseMainWindow()
  }
  Start-Sleep -Seconds 3
  Get-Process -Name Acrobat, AcroRd32 -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
}
