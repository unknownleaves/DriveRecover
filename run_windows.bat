@echo off
rem Runs DriveRecover from source (no build needed). Windows will ask for admin rights.
cd /d "%~dp0"
start "" pyw -3 DriveRecover.py %*
