/*
 * Python binding for the pinned MLT 7.42.0 stack.
 *
 * This wraps MLT's own interface (src/swig/mlt.i) unchanged and adds the one call
 * that interface leaves unusable from Python: frame audio.  MLT++ declares
 * Frame::get_audio with C++ reference arguments, which SWIG exposes as pointers,
 * so Python cannot call it.  frame_get_audio mirrors the official frame_get_image
 * helper and returns the mixed samples of one frame as 16-bit PCM.
 */

// mlt.i declares its own shadow features inside "namespace Mlt { ... }"; this file
// does not open that namespace, so the declaration is named in full.
%feature("shadow") Mlt::Frame::get_audio(mlt_audio_format&, int&, int&, int&) %{
    def get_audio(*args): return _mlt7.frame_get_audio(*args)
%}

%include "mlt.i"

%{
// The caller states how many samples this frame carries: frames of a rational frame
// rate do not all have the same count.  MLT converts the native sample format to s16.
binary_data frame_get_audio( Mlt::Frame &frame, int frequency, int channels, int samples )
{
	mlt_audio_format format = mlt_audio_s16;
	int rate = frequency, chans = channels, count = samples;
	void *buffer = frame.get_audio( format, rate, chans, count );
	binary_data result = {
		( buffer != NULL && format == mlt_audio_s16 ) ? count * chans * 2 : 0,
		(char*) buffer
	};
	return result;
}
%}

binary_data frame_get_audio( Mlt::Frame &frame, int frequency, int channels, int samples );
