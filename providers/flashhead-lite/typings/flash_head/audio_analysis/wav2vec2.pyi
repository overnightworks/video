import transformers

# Upstream's `forward` takes `seq_len`, which transformers' own does not allow an
# override to add; callers reach it through the module's call.
class Wav2Vec2Model(transformers.Wav2Vec2Model): ...
